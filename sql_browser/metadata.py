"""Curated metadata: the semantic layer the database itself can't provide.

Schema inspection (database.py) and profiling (profiler.py) tell the LLM what a
database *is* - tables, types, the values a column actually holds. Neither can
tell it what any of that *means*: that `status = 'S'` is what a user calls
"shipped", that `orders` joins `customers` through `customer_id`, that money is
stored in cents, or that test rows should always be excluded. Those are the
mistakes a local model actually makes, and no amount of introspection fixes
them - the knowledge lives with whoever owns the data.

So this module loads a hand-authored (or LLM-drafted) YAML sidecar found next
to the database, and reconciles it against the real schema. Two rules govern
the design:

**Metadata is additive, never authoritative.** Types, keys and the set of values
a column contains always come from the database. A `values:` block only attaches
labels and synonyms to codes; one the data doesn't hold is shown to the model as "not in
the data yet". A table or column that doesn't exist is dropped and reported as a warning. The result
is a guarantee worth having: a stale or wrong metadata file can make the prompt
less helpful, but it can never make the tool assert something false about the
data.

**Metadata never breaks a session.** A missing file, unparseable YAML or a
schema that has drifted underneath all degrade to warnings, exactly as a failed
profiling run does. You always get a usable browser.

Declared foreign keys (``PRAGMA foreign_key_list``) are folded into the same
relationship list, so a SQLite file with real constraints gets a join graph with
no authoring at all - and an Excel workbook, which has no constraints to read,
gets one as soon as someone writes the relationships down.
"""

import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
import math
import re
from typing import Any, ClassVar, Dict, List, Optional, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import LiteralScalarString, ScalarString, SingleQuotedScalarString

from .database import DatabaseInspector
from .logger import get_logger
from .sql_guard import build_schema, find_schema_problems

logger = get_logger(__name__)

#: Schema version understood by this module. A file declaring anything else is
#: still loaded (fields are optional, so a newer file mostly degrades cleanly)
#: but the mismatch is reported.
SUPPORTED_VERSION = 1

#: Sidecar filenames tried in order, relative to the source file's directory.
#: `<stem>.meta.yaml` wins so a directory of databases can each have their own.
SIDECAR_SUFFIXES = (".meta.yaml", ".meta.yml")
SIDECAR_SHARED_NAMES = ("sql-browser.meta.yaml", "sql-browser.meta.yml")

#: How many distinct values to pull when verifying a `values:` block against a
#: column that wasn't profiled as an enum. If a column has more distinct values
#: than this we can't enumerate them, so declared codes are kept unverified
#: rather than wrongly dropped.
VALUE_CHECK_LIMIT = 200


class MetadataError(Exception):
    """Raised when a metadata file exists but cannot be read or parsed."""


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #

class _LenientModel(BaseModel):
    """Base model that treats a key with nothing under it as absent, and a bare number as text.

    In YAML, a key whose body is only comments parses as None:

        rules: []
        relationships:
          # - from: orders.customer_id

    That is what a half-filled-in file looks like, and it should load, not
    raise. Dropping None-valued keys lets each field's default apply.
    """

    model_config = ConfigDict(coerce_numbers_to_str=True)

    #: Keys that are computed, never read from a file.
    NEVER_FROM_FILE: ClassVar[Tuple[str, ...]] = ()

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {key: value for key, value in data.items()
                    if value is not None and key not in cls.NEVER_FROM_FILE}
        return data


class ColumnValue(_LenientModel):
    """What one code in a column means, e.g. 'S' -> "Shipped"."""

    NEVER_FROM_FILE: ClassVar[Tuple[str, ...]] = ("in_data",)

    label: str
    synonyms: List[str] = Field(default_factory=list)
    #: False when the data holds no such value yet. Set by reconcile, never read from or written to a file.
    in_data: bool = Field(default=True, exclude=True)

    @classmethod
    def coerce(cls, value: Any) -> Any:
        """Allow the shorthand ``P: Pending`` alongside ``P: {label: Pending}``."""
        if isinstance(value, str):
            return {"label": value}
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return {"label": str(value)}
        return value


class ColumnMeta(_LenientModel):
    """Curated facts about one column. Every field is optional."""

    description: Optional[str] = None
    synonyms: List[str] = Field(default_factory=list)
    #: Free-form semantic tag (money, timestamp, percentage, code, ...). Carried
    #: into the prompt as a hint; deliberately not an enum so a team can invent
    #: the vocabulary that suits their data.
    semantic_type: Optional[str] = None
    unit: Optional[str] = None
    values: Dict[str, ColumnValue] = Field(default_factory=dict)
    pii: bool = False
    #: Marks the column to use for relative time filters ("last month") when the
    #: user names no column. At most one per table is meaningful.
    default_time_column: bool = False

    @field_validator("values", mode="before")
    @classmethod
    def _normalize_values(cls, value: Any) -> Any:
        """Stringify YAML keys, expand the shorthand, and drop unfilled entries.

        YAML turns an unquoted `1:` into an int key and `true:` into a bool, so
        keys are coerced to str here - they're compared against SQL literals as
        text downstream.

        Entries with a blank label and no synonyms are dropped, because a generated scaffold
        pre-fills the real codes and leaves the meanings empty: until someone
        types them, `'CA': ""` has nothing to contribute and must not reach the
        prompt as `'CA'=`.
        """
        if not isinstance(value, dict):
            return value

        normalized = {}
        for code, meaning in value.items():
            if meaning is None:  # a code with nothing under it yet
                continue
            coerced = ColumnValue.coerce(meaning)
            if isinstance(coerced, dict) and not str(coerced.get("label") or "").strip():
                if not coerced.get("synonyms"):
                    continue
                coerced = {**coerced, "label": str(code)}  # synonyms alone: the code is its own label
            normalized[str(code)] = coerced
        return normalized


class TableMeta(_LenientModel):
    """Curated facts about one table."""

    description: Optional[str] = None
    synonyms: List[str] = Field(default_factory=list)
    #: What one row represents ("order", "order line", "customer-month"). The
    #: single most useful thing to state: it's how a model knows whether to
    #: count rows or count distinct keys.
    grain: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    columns: Dict[str, ColumnMeta] = Field(default_factory=dict)


class Relationship(_LenientModel):
    """A join edge between two tables, written as `table.column` on each side.

    A composite key is expressed by giving both sides a comma-separated column
    list - `from: offices.country, offices.region_code`. Keeping the columns of
    one constraint together matters: joining a composite key on only one of its
    columns fans out and returns wrong rows, so presenting them as separate
    edges would be presenting an invalid join path as valid.
    """

    model_config = ConfigDict(populate_by_name=True, coerce_numbers_to_str=True)

    #: `from` is a Python keyword, so the field is `from_` with a YAML alias.
    from_: str = Field(alias="from")
    to: str
    cardinality: Optional[str] = None
    note: Optional[str] = None
    #: True when this edge came from PRAGMA foreign_key_list rather than the file.
    declared: bool = False

    @field_validator("from_", "to", mode="before")
    @classmethod
    def _normalize_refs(cls, value: Any) -> Any:
        """Accept a YAML list of columns as well as a comma-separated string."""
        if isinstance(value, (list, tuple)):
            return ", ".join(str(item) for item in value)
        return value

    @property
    def from_refs(self) -> List[str]:
        """The `table.column` references on the child side, in key order."""
        return _split_refs(self.from_)

    @property
    def to_refs(self) -> List[str]:
        """The `table.column` references on the parent side, in key order."""
        return _split_refs(self.to)

    @property
    def from_table(self) -> str:
        return _split_ref(self.from_refs[0])[0] if self.from_refs else ""

    @property
    def to_table(self) -> str:
        return _split_ref(self.to_refs[0])[0] if self.to_refs else ""

    @property
    def is_composite(self) -> bool:
        return len(self.from_refs) > 1

    @property
    def key(self) -> Tuple[str, str]:
        """Identity for de-duplicating file-declared against PRAGMA-derived edges."""
        return (self.from_, self.to)

    def describe(self) -> str:
        """Render the edge for a prompt or a UI.

        A composite key is grouped so it reads as one join on several columns
        rather than as several separate joins:
        ``offices.(country, region_code) -> regions.(country, code)``
        """
        return f"{_group_refs(self.from_refs)} -> {_group_refs(self.to_refs)}"


class GlossaryTerm(_LenientModel):
    """A business term and what it means in this database."""

    term: str
    means: str


class ExampleQuery(_LenientModel):
    """A curated question -> SQL pair, used to few-shot the model.

    Rendered as an actual prior turn in the chat (see
    `LLMQueryTranslator.translate_to_sql`), not as prose in the schema text -
    a demonstrated format is followed far more reliably than a described one,
    which is the whole point of curating these. Reconciliation runs the SQL
    through `sql_guard.find_schema_problems()` and drops anything that
    doesn't bind against the live schema: an example referencing a dropped
    column would actively teach the model the wrong thing, which is worse
    than no example at all.
    """

    question: str
    sql: str


class DatabaseMeta(_LenientModel):
    """Database-wide context: what this data is and how to read it."""

    description: Optional[str] = None
    #: Cross-cutting storage conventions, e.g. {"currency": "cents"}.
    conventions: Dict[str, str] = Field(default_factory=dict)
    glossary: List[GlossaryTerm] = Field(default_factory=list)
    #: Standing instructions applied to every query ("exclude is_test = 1").
    rules: List[str] = Field(default_factory=list)


class Metadata(_LenientModel):
    """A whole metadata document."""

    version: int = SUPPORTED_VERSION
    database: DatabaseMeta = Field(default_factory=DatabaseMeta)
    tables: Dict[str, TableMeta] = Field(default_factory=dict)
    relationships: List[Relationship] = Field(default_factory=list)
    examples: List[ExampleQuery] = Field(default_factory=list)
    NEVER_FROM_FILE: ClassVar[Tuple[str, ...]] = ("notes",)

    #: Things worth knowing that are not wrong, such as a documented value the data does not hold yet.
    notes: List[str] = Field(default_factory=list, exclude=True)

    @property
    def is_empty(self) -> bool:
        """True when there's nothing worth adding to a prompt."""
        db = self.database
        return not (
            db.description
            or db.conventions
            or db.glossary
            or db.rules
            or self.tables
            or self.relationships
            or self.examples
        )

    def table(self, name: str) -> TableMeta:
        """Return a table's metadata, or an empty one - callers needn't branch."""
        return self.tables.get(name) or TableMeta()

    def column(self, table: str, column: str) -> ColumnMeta:
        """Return a column's metadata, or an empty one."""
        return self.table(table).columns.get(column) or ColumnMeta()


class Prose(_LenientModel):
    """The canonical, free-form metadata a human actually edits.

    The structured blocks above (``Metadata``) are a *generated* artifact: the
    LLM parses each of these prose sections into a structured stanza, which is
    then reconciled against the real schema. Prose is therefore the source of
    truth, and Save regenerates the structured blocks, keeping what was typed by hand. ``tables`` is keyed
    by the real (sanitized) table name so each table is parsed on its own - one
    bad LLM response costs one table, mirroring ``draft_metadata``.

    Every section is optional. A section left blank is not regenerated; its
    existing structured block is preserved untouched (see
    ``regenerate_structured``), which is what keeps a hand-authored legacy file
    from being wiped by a Save.
    """

    database: Optional[str] = None
    tables: Dict[str, str] = Field(default_factory=dict)
    relationships: Optional[str] = None
    examples: Optional[str] = None

    @field_validator("database", "relationships", "examples", mode="before")
    @classmethod
    def _clean_text(cls, value: Any) -> Any:
        """Strip surrounding whitespace and treat an all-blank block as absent.

        This keeps the prose digest stable: an editor that submits ``""`` or a
        trailing newline for an untouched section must hash the same as one that
        omits it, or the file would look perpetually stale.
        """
        if isinstance(value, str):
            return value.replace("\r\n", "\n").replace("\r", "\n").strip() or None
        return value

    @field_validator("tables", mode="before")
    @classmethod
    def _clean_tables(cls, value: Any) -> Any:
        """Stringify keys and drop tables whose prose is blank."""
        if not isinstance(value, dict):
            return value
        cleaned = {}
        for name, text in value.items():
            if isinstance(text, str) and text.strip():
                cleaned[str(name)] = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        return cleaned

    @property
    def is_empty(self) -> bool:
        """True when there's no prose to regenerate structured metadata from."""
        return not (
            self.database or self.tables or self.relationships or self.examples
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _split_ref(ref: str) -> Tuple[str, str]:
    """Split a `table.column` reference. Returns ("", ref) if malformed."""
    table, _, column = ref.partition(".")
    if not column:
        return "", ref
    return table, column


def _split_refs(refs: str) -> List[str]:
    """Split one side of a relationship into its `table.column` references."""
    return [part.strip() for part in refs.split(",") if part.strip()]


def _group_refs(refs: List[str]) -> str:
    """Render one side of an edge, collapsing a composite key onto its table.

    ``["offices.country", "offices.region_code"]`` becomes
    ``offices.(country, region_code)`` so the columns read as one key. Falls
    back to a plain join when the references don't share a table, which only
    happens in a malformed file.
    """
    if not refs:
        return ""
    if len(refs) == 1:
        return refs[0]

    tables = {_split_ref(ref)[0] for ref in refs}
    if len(tables) != 1:
        return ", ".join(refs)
    table = next(iter(tables))
    columns = ", ".join(_split_ref(ref)[1] for ref in refs)
    return f"{table}.({columns})"


# --------------------------------------------------------------------------- #
# Discovery and loading
# --------------------------------------------------------------------------- #

def discover(source_path: Path) -> Optional[Path]:
    """Find the sidecar metadata file for a source file, if there is one.

    Note this takes the *source* path, not the connected database: an Excel
    workbook is converted to a throwaway SQLite file, and the metadata lives
    next to the workbook the user actually maintains.

    Args:
        source_path: The database or workbook the user opened

    Returns:
        Path to the metadata file, or None if none of the candidates exist
    """
    directory = source_path.parent
    candidates = [
        directory / f"{source_path.stem}{suffix}" for suffix in SIDECAR_SUFFIXES
    ]
    candidates += [directory / name for name in SIDECAR_SHARED_NAMES]

    for candidate in candidates:
        if candidate.is_file():
            logger.info(f"Found metadata file: {candidate}")
            return candidate
    return None


def load(path: Path, problems: Optional[List[str]] = None) -> Metadata:
    """Load and validate a metadata file.

    With a ``problems`` list, an entry that doesn't fit is left out and named there, and the rest
    of the file still loads. Without one, the first such entry raises.

    Args:
        path: Path to a YAML metadata file

    Returns:
        The parsed metadata

    Raises:
        MetadataError: The file can't be read, isn't a YAML mapping, or doesn't
            match the expected structure
    """
    loader = None
    try:
        loader = _UniqueKeyLoader(path.read_text(encoding="utf-8"))
        raw = loader.get_single_data()
    except (OSError, ValueError, yaml.YAMLError) as e:  # ValueError: not UTF-8, or a date like 2024-13-45
        raise MetadataError(f"could not read {path.name}: {e}")
    finally:
        if loader is not None:
            loader.dispose()

    # An empty file is a legitimate starting point, not an error.
    if raw is None:
        return Metadata()
    if not isinstance(raw, dict):
        raise MetadataError(
            f"{path.name}: expected a YAML mapping at the top level, got {type(raw).__name__}"
        )

    bad_names = [f"{key!r} appears twice - the last one is used" for key in loader.duplicates]
    bad_names += _clean_names(raw)
    if bad_names and problems is None:
        raise MetadataError(f"{path.name}: {bad_names[0]}")
    if problems is not None:
        problems.extend(bad_names)
    unknown = _unknown_key_notes(raw)

    removed: Dict[int, List[int]] = {}
    while True:
        try:
            loaded = Metadata.model_validate(raw)
            loaded.notes = unknown
            return loaded
        except ValidationError as e:
            error = e.errors()[0]
            where = _drop_entry(raw, error["loc"], removed) if problems is not None else None
            if where is None:
                raise MetadataError(f"{path.name}: {e}")
            problems.append(f"{where}: {error['msg']} - ignored")


_STR_TAG = "tag:yaml.org,2002:str"
_NULL_TAG = "tag:yaml.org,2002:null"
_MERGE_TAG = "tag:yaml.org,2002:merge"


class _UniqueKeyLoader(yaml.SafeLoader):
    """PyYAML's loader, noting a key written twice in one mapping (PyYAML keeps the last)."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.duplicates: List[str] = []

    @staticmethod
    def _as_text(node: Any, keep_null: bool = True) -> None:
        """Read a plain scalar as the text written (``No``, ``007``, ``12:30``), not as a YAML 1.1 value."""
        if isinstance(node, yaml.ScalarNode) and not (keep_null and node.tag == _NULL_TAG):
            node.tag = _STR_TAG

    def construct_mapping(self, node: Any, deep: bool = False) -> Dict[Any, Any]:
        seen = set()
        for key_node, value_node in getattr(node, "value", []):
            if key_node.tag == _MERGE_TAG:
                continue
            # Names are text. So are the words people write: synonyms, labels, a code's shorthand label.
            if isinstance(key_node, yaml.ScalarNode):
                self._as_text(key_node, keep_null=False)  # a name is text, even ``~``
                word = key_node.value
                if word == "synonyms" and isinstance(value_node, yaml.SequenceNode):
                    for item in value_node.value:
                        self._as_text(item)
                elif word == "label":
                    self._as_text(value_node)
                elif word == "values" and isinstance(value_node, yaml.MappingNode):
                    for _code, meaning in value_node.value:
                        self._as_text(meaning)
            try:
                key = self.construct_object(key_node, deep=True)
                if key in seen and str(key) not in self.duplicates:
                    self.duplicates.append(str(key))
                seen.add(key)
            except TypeError:  # an unhashable key: leave it to the normal error
                break
        return super().construct_mapping(node, deep)


def _known_keys(model: Any) -> set:
    keys = set(model.model_fields) | set(model.NEVER_FROM_FILE)
    keys |= {f.alias for f in model.model_fields.values() if f.alias}
    return keys


def _unknown_key_notes(raw: dict) -> List[str]:
    """Name every key the metadata doesn't use (``owner:``, a misspelt ``synonym:``): a note, not an error."""
    notes: List[str] = []

    def check(node: Any, model: Any, where: str, extra: Tuple[str, ...] = ()) -> None:
        if isinstance(node, dict):
            known = _known_keys(model) | set(extra)
            for key in node:
                if str(key) not in known:
                    notes.append(f"{where or 'top level'}: unknown key {str(key)!r} - not used")

    check(raw, Metadata, "", ("prose", "_generated"))
    check(raw.get("database"), DatabaseMeta, "database")
    for list_key, model in (("relationships", Relationship), ("examples", ExampleQuery)):
        if isinstance(raw.get(list_key), list):
            for i, item in enumerate(raw[list_key]):
                check(item, model, f"{list_key}.{i}")
    tables = raw.get("tables")
    for table, table_meta in (tables.items() if isinstance(tables, dict) else []):
        check(table_meta, TableMeta, f"tables.{table}")
        columns = table_meta.get("columns") if isinstance(table_meta, dict) else None
        for column, column_meta in (columns.items() if isinstance(columns, dict) else []):
            check(column_meta, ColumnMeta, f"tables.{table}.columns.{column}")
            values = column_meta.get("values") if isinstance(column_meta, dict) else None
            for code, meaning in (values.items() if isinstance(values, dict) else []):
                check(meaning, ColumnValue, f"tables.{table}.columns.{column}.values.{code}")
    return notes


def _clean_names(raw: dict) -> List[str]:
    """Drop table, column and value entries whose name YAML read as a boolean, date or null.

    ``No:`` is false and ``2024-01-05:`` a date, so the name the person meant is gone. Returns one
    message per entry dropped. A name read as a number is kept as text.
    """
    messages: List[str] = []

    def names(node: Any, where: str) -> Any:
        """``node`` with only the usable names; an entry with nothing under it becomes {}."""
        if not isinstance(node, dict):
            return node
        clean = {}
        for key, entry in node.items():
            if isinstance(key, bool) or key is None or not isinstance(key, (str, int, float)):
                kind = "null" if key is None else type(key).__name__
                messages.append(f"{where}: the name {key!r} was read as {kind}; "
                                f"put it in quotes to keep it - ignored")
                continue
            clean[str(key)] = entry
        return clean

    def entries(node: Any) -> Any:
        return {k: ({} if v is None else v) for k, v in node.items()} if isinstance(node, dict) else node

    database = raw.get("database")
    if isinstance(database, dict) and isinstance(database.get("conventions"), dict):
        database["conventions"] = names(database["conventions"], "database.conventions")

    tables = raw.get("tables")
    if isinstance(tables, dict):
        tables = entries(names(tables, "tables"))
        raw["tables"] = tables
        for table, table_meta in tables.items():
            if not isinstance(table_meta, dict) or not isinstance(table_meta.get("columns"), dict):
                continue
            columns = entries(names(table_meta["columns"], f"tables.{table}.columns"))
            table_meta["columns"] = columns
            for column, column_meta in columns.items():
                if isinstance(column_meta, dict) and isinstance(column_meta.get("values"), dict):
                    column_meta["values"] = names(column_meta["values"], f"tables.{table}.columns.{column}.values")
    return messages


def _drop_entry(raw: Any, loc: Tuple[Any, ...], removed: Dict[int, List[int]]) -> Optional[str]:
    """Remove the smallest entry of ``raw`` that contains ``loc`` and return its place.

    A missing key has no entry of its own, so its parent goes. Keys are matched as text, because
    a code such as ``1`` was read as a number. A list position is reported as it was in the file
    (``removed`` remembers the entries already taken out of each list). None when there is nothing
    to remove.
    """
    parents: List[Tuple[Any, Any]] = []
    names: List[str] = []
    node = raw
    for part in loc:
        if isinstance(node, dict):
            key = next((k for k in node if str(k) == str(part)), None)
            name = str(key)
        elif isinstance(node, list) and isinstance(part, int) and part < len(node):
            key = part
            name = str(_original_index(removed.get(id(node), []), part))
        else:
            key = None
        if key is None:
            break
        parents.append((node, key))
        names.append(name)
        node = node[key]
    if not parents:
        return None
    parent, key = parents[-1]
    if isinstance(parent, list):
        removed.setdefault(id(parent), []).append(int(names[-1]))
    del parent[key]
    return ".".join(names)


def _original_index(taken: List[int], index: int) -> int:
    """The file position of the entry now at ``index``, given the original positions already removed."""
    original = index
    for position in sorted(taken):
        if position <= original:
            original += 1
    return original


def _read_yaml_mapping(path: Path) -> Optional[dict]:
    """Read a YAML file as a mapping, or return None. Never raises.

    The prose helpers below all degrade to "no prose" rather than failing: a
    legacy file with no ``prose:`` key, or an unreadable one, must still load a
    session, exactly as ``load`` treats a missing curated block.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return None
    return raw if isinstance(raw, dict) else None


def load_prose(path: Path) -> Prose:
    """Load the canonical ``prose:`` block from a sidecar. Never raises.

    A legacy structured-only file (no ``prose:`` key) yields an empty ``Prose``,
    so nothing about the existing hand-authored workflow changes.
    """
    raw = _read_yaml_mapping(path)
    if raw is None:
        return Prose()
    block = raw.get("prose")
    if not isinstance(block, dict):
        return Prose()
    try:
        return Prose.model_validate(block)
    except Exception as e:
        logger.warning(f"Metadata: couldn't parse prose in {path.name}: {e}")
        return Prose()


def load_generated_digest(path: Path) -> Optional[str]:
    """Return the prose digest recorded the last time blocks were generated.

    Used to detect prose that has been edited since its structured blocks were
    generated (a staleness warning), without ever calling the LLM at load time.
    """
    raw = _read_yaml_mapping(path)
    if raw is None:
        return None
    generated = raw.get("_generated")
    if isinstance(generated, dict) and generated.get("from_prose_digest"):
        return str(generated["from_prose_digest"])
    return None


def prose_digest(prose: Prose) -> str:
    """A stable content hash of the prose, used to detect staleness on load."""
    payload = json.dumps(
        prose.model_dump(exclude_none=True), sort_keys=True, ensure_ascii=False
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Reconciliation against the real schema
# --------------------------------------------------------------------------- #

def _foreign_key_relationships(db_inspector: DatabaseInspector) -> List[Relationship]:
    """Build relationships from the database's own declared foreign keys.

    One relationship per constraint, so the columns of a composite key stay
    together as a single join path.
    """
    relationships = []
    for table in db_inspector.get_tables():
        for fk in db_inspector.get_foreign_keys(table):
            child_refs = [f"{table}.{child}" for child, _ in fk["columns"]]
            parent_refs = [f"{fk['table']}.{parent}" for _, parent in fk["columns"]]
            if not child_refs:
                continue
            relationships.append(
                Relationship(
                    from_=", ".join(child_refs),
                    to=", ".join(parent_refs),
                    cardinality="many_to_one",
                    declared=True,
                )
            )
    return relationships


def _actual_values(
    db_inspector: DatabaseInspector, table: str, column: str
) -> Optional[set]:
    """Return the set of values a column holds, as strings, or None if unknown.

    Prefers the cached enum profile - a column worth documenting with a value
    dictionary is low-cardinality, so the profiler has almost always already
    enumerated it. Falls back to a bounded DISTINCT query, and returns None if
    that hits the bound, meaning "can't enumerate, don't drop anything".
    """
    profile_entry = db_inspector.profile.get(table, {}).get(column)
    if profile_entry and profile_entry.get("type") == "enum":
        return {str(v) for v in profile_entry["values"]}

    try:
        values = db_inspector.get_distinct_values(table, column, limit=VALUE_CHECK_LIMIT)
    except Exception as e:
        logger.debug(f"Could not read distinct values for {table}.{column}: {e}")
        return None

    if len(values) >= VALUE_CHECK_LIMIT:
        return None
    return {str(v) for v in values if v is not None}


def _same_number(a: str, b: str) -> bool:
    try:
        x, y = float(a), float(b)
    except ValueError:
        return False
    return math.isfinite(x) and x == y


def _is_numeric_column(db_inspector: DatabaseInspector, table: str, column: str) -> bool:
    try:
        for col in db_inspector.get_table_schema(table):
            if col["name"] == column:
                return bool(re.search(r"INT|REAL|FLOA|DOUB|DEC|NUM", str(col.get("type") or "").upper()))
    except Exception:
        pass
    return False


def _data_value_for(code: str, actual: set, numeric: bool = False) -> Optional[str]:
    """The value the data holds that ``code`` names: itself, or the one differing only by case or spacing,
    or in a numeric column by number form (``1`` and ``1.0``). None when there is none or several."""
    if code in actual:
        return code
    found = [a for a in actual
             if a.strip().lower() == code.strip().lower() or (numeric and _same_number(a, code))]
    return found[0] if len(found) == 1 else None


def _reconcile_columns(
    db_inspector: DatabaseInspector,
    table: str,
    table_meta: TableMeta,
    real_columns: set,
    warnings: List[str],
    notes: List[str],
) -> Dict[str, ColumnMeta]:
    """Drop column entries that don't exist in the database, and mark value codes it doesn't hold.

    Such a code is kept: with "Paid out" documented for 'Matured' and no matured row yet, the right
    answer to "which are paid out?" is a filter that finds none, not a guess at some other filter.
    """
    kept: Dict[str, ColumnMeta] = {}

    for column, column_meta in table_meta.columns.items():
        if column not in real_columns:
            warnings.append(f"{table}.{column}: no such column - ignored")
            continue

        if column_meta.values:
            actual = _actual_values(db_inspector, table, column)
            if actual is not None:
                values = {}
                numeric = _is_numeric_column(db_inspector, table, column)
                for code, meaning in column_meta.values.items():
                    real = _data_value_for(code, actual, numeric)
                    if real is not None and real != code and real not in column_meta.values:
                        notes.append(f"{table}.{column}: {code!r} is written {real!r} in the data - used that")
                        code = real
                    values[code] = meaning
                column_meta = column_meta.model_copy(update={"values": values})
                missing = [code for code in column_meta.values if code not in actual]
                if missing:
                    notes.append(
                        f"{table}.{column}: not in the data yet: {', '.join(repr(c) for c in missing)}"
                    )
                    column_meta = column_meta.model_copy(
                        update={
                            "values": {
                                code: meaning.model_copy(update={"in_data": code in actual})
                                for code, meaning in column_meta.values.items()
                            }
                        }
                    )

        _warn_on_ambiguous_labels(table, column, column_meta, warnings)
        kept[column] = column_meta

    return kept


def _warn_on_ambiguous_labels(
    table: str, column: str, column_meta: ColumnMeta, warnings: List[str]
) -> None:
    """Report labels or synonyms that don't identify a single code.

    Worth surfacing rather than logging quietly: the whole point of a value
    dictionary is that a phrase maps to one code, so a collision means the
    dictionary can't do its job for that phrase - and resolve_label will decline
    to rewrite it rather than guess.
    """
    values = column_meta.values
    if len(values) < 2:
        return

    claims: Dict[str, List[str]] = {}
    for code, meaning in values.items():
        for phrase in [meaning.label, *meaning.synonyms]:
            normalized = phrase.strip().lower()
            if normalized:
                claims.setdefault(normalized, []).append(code)

    for phrase, codes in claims.items():
        in_data = [c for c in codes if values[c].in_data]
        if len(codes) > 1 and len(in_data) != 1:  # the one in the data wins, as resolve_label does
            warnings.append(
                f"{table}.{column}: {phrase!r} is claimed by "
                f"{', '.join(repr(c) for c in codes)} - too ambiguous to resolve, "
                f"so it won't be corrected automatically"
            )

    # A label that is also a different code is confusing for the same reason,
    # though harmless in practice: a literal matching a real code is left alone
    # before labels are ever consulted.
    for code, meaning in values.items():
        normalized = meaning.label.strip().lower()
        collides = [
            other for other in values if other != code and other.lower() == normalized
        ]
        if collides:
            warnings.append(
                f"{table}.{column}: label {meaning.label!r} on {code!r} is also the "
                f"code {collides[0]!r} - the code wins"
            )


def _reconcile_relationships(
    metadata: Metadata,
    db_inspector: DatabaseInspector,
    columns_by_table: Dict[str, set],
    warnings: List[str],
) -> List[Relationship]:
    """Validate authored edges, then union in the declared foreign keys."""
    kept: List[Relationship] = []
    seen: set = set()

    def endpoint_exists(ref: str) -> bool:
        table, column = _split_ref(ref)
        return bool(table) and column in columns_by_table.get(table, set())

    for relationship in metadata.relationships:
        from_refs, to_refs = relationship.from_refs, relationship.to_refs

        if not from_refs or not to_refs:
            warnings.append(
                f"relationship {relationship.describe()}: "
                f"both sides need a table.column reference - ignored"
            )
            continue
        # A composite key must pair up, or the join it describes is unusable.
        if len(from_refs) != len(to_refs):
            warnings.append(
                f"relationship {relationship.describe()}: "
                f"{len(from_refs)} column(s) on the left but {len(to_refs)} on the "
                f"right - ignored"
            )
            continue
        if not all(endpoint_exists(ref) for ref in from_refs + to_refs):
            warnings.append(
                f"relationship {relationship.describe()}: "
                f"unknown table or column - ignored"
            )
            continue

        if relationship.key in seen:
            continue
        seen.add(relationship.key)
        kept.append(relationship)

    # Declared FKs come second so an authored edge keeps its note/cardinality.
    for relationship in _foreign_key_relationships(db_inspector):
        if relationship.key in seen:
            continue
        seen.add(relationship.key)
        kept.append(relationship)

    return kept


def _reconcile_examples(
    metadata: Metadata, db_inspector: DatabaseInspector, warnings: List[str]
) -> List[ExampleQuery]:
    """Drop examples whose SQL doesn't bind against the live schema.

    Applies the same additive-only guarantee as everything else here: an
    example is only ever a hint for how to answer, so one that references a
    dropped or renamed column must not survive to mislead the model - it's
    strictly worse than having no example for that shape of question.
    """
    if not metadata.examples:
        return []

    schema = build_schema(db_inspector)
    kept = []
    for example in metadata.examples:
        problems = find_schema_problems(example.sql, schema)
        if problems:
            warnings.append(
                f"example {example.question!r}: SQL doesn't match the schema - "
                f"ignored ({'; '.join(problems)})"
            )
            continue
        kept.append(example)
    return kept


def reconcile(
    metadata: Metadata, db_inspector: DatabaseInspector
) -> Tuple[Metadata, List[str]]:
    """Strip anything the database doesn't actually have, and add its own facts.

    This is where the additive-only guarantee is enforced: every reference in
    the file is checked against the live schema and dropped if it doesn't
    resolve, so nothing downstream has to wonder whether the metadata is true.
    Declared foreign keys are merged in, which is also what gives a database
    with no metadata file at all a usable join graph.

    Args:
        metadata: Freshly loaded metadata (may be empty)
        db_inspector: A connected inspector, ideally already profiled

    Returns:
        (reconciled metadata, human-readable warnings)
    """
    warnings: List[str] = []
    notes: List[str] = list(metadata.notes)

    if metadata.version != SUPPORTED_VERSION:
        warnings.append(
            f"metadata version {metadata.version} is not supported "
            f"(expected {SUPPORTED_VERSION}) - reading it anyway"
        )

    real_tables = db_inspector.get_tables()
    columns_by_table = {
        table: {col["name"] for col in db_inspector.get_table_schema(table)}
        for table in real_tables
    }

    kept_tables: Dict[str, TableMeta] = {}
    for table, table_meta in metadata.tables.items():
        if table not in columns_by_table:
            warnings.append(f"table '{table}': no such table - ignored")
            continue
        kept_tables[table] = table_meta.model_copy(
            update={
                "columns": _reconcile_columns(
                    db_inspector, table, table_meta, columns_by_table[table], warnings, notes
                )
            }
        )

    relationships = _reconcile_relationships(
        metadata, db_inspector, columns_by_table, warnings
    )
    examples = _reconcile_examples(metadata, db_inspector, warnings)

    reconciled = metadata.model_copy(
        update={
            "tables": kept_tables,
            "relationships": relationships,
            "examples": examples,
            "notes": notes,
        }
    )

    for warning in warnings:
        logger.warning(f"Metadata: {warning}")
    return reconciled, warnings


def resolve_metadata(
    db_inspector: DatabaseInspector,
    source_path: Optional[Path] = None,
    override: Optional[Path] = None,
    use_file: bool = True,
) -> Tuple[Metadata, List[str]]:
    """Load, reconcile and return the metadata for a database. Never raises.

    The single entry point both the CLI and the web session use. Every failure
    becomes a warning, because losing the semantic layer should degrade the
    prompt, not the session.

    Args:
        db_inspector: A connected inspector, ideally already profiled
        source_path: The file the user opened, used for sidecar discovery
            (the workbook, not the temporary database, for Excel input)
        override: An explicit metadata file path, bypassing discovery
        use_file: When False, skip the sidecar entirely. Foreign keys are still
            read - those are facts from the database, not curated metadata.

    Returns:
        (reconciled metadata, human-readable warnings)
    """
    metadata = Metadata()
    warnings: List[str] = []

    path: Optional[Path] = None
    if use_file:
        if override is not None:
            path = override
            if not path.is_file():
                warnings.append(f"metadata file not found: {path}")
                path = None
        elif source_path is not None:
            path = discover(source_path)

    if path is not None:
        try:
            metadata = load(path, warnings)
            logger.info(f"Loaded metadata from {path}")
        except MetadataError as e:
            warnings.append(str(e))
            logger.warning(f"Metadata: {e}")
            metadata = Metadata()

    reconciled, reconcile_warnings = reconcile(metadata, db_inspector)

    # Staleness check: prose is canonical, so if it has been edited since the
    # structured blocks were generated, those blocks are out of date. This is
    # LLM-free - regeneration only ever happens on an explicit Save.
    if path is not None:
        prose = load_prose(path)
        if not prose.is_empty and load_generated_digest(path) != prose_digest(prose):
            warnings.append(
                "metadata prose has changed since the structured blocks were last "
                "generated - open the metadata editor and Save to regenerate them"
            )

    return reconciled, warnings + reconcile_warnings


# --------------------------------------------------------------------------- #
# Regenerating structured metadata from prose (the only LLM step)
# --------------------------------------------------------------------------- #

def _coerce_list(raw: Any, key: str) -> List[Any]:
    """Pull a list out of an LLM JSON reply.

    ``format="json"`` forces the model to return an object, so a list section
    (relationships, examples) arrives as ``{"relationships": [...]}``; accept
    either that or a bare list, and anything else as empty.
    """
    if isinstance(raw, dict):
        items = raw.get(key)
    else:
        items = raw
    return items if isinstance(items, list) else []


def _coerce_relationships(raw: Any, warnings: List[str]) -> List["Relationship"]:
    result: List[Relationship] = []
    for item in _coerce_list(raw, "relationships"):
        try:
            result.append(Relationship.model_validate(item))
        except Exception:
            warnings.append("relationships prose: skipped an edge the model returned")
    return result


def _coerce_examples(raw: Any, warnings: List[str]) -> List["ExampleQuery"]:
    result: List[ExampleQuery] = []
    for item in _coerce_list(raw, "examples"):
        try:
            result.append(ExampleQuery.model_validate(item))
        except Exception:
            warnings.append("examples prose: skipped an example the model returned")
    return result


def _without_invented_values(
    table_meta: TableMeta, table: str, prose_text: str, db_inspector: DatabaseInspector, warnings: List[str],
    documented: Optional[TableMeta] = None,
) -> TableMeta:
    """Leave out value codes the model made up: neither the data nor the prose has them.

    A code naming a real or already documented one (``p`` for ``P``) is first written as that one, so
    it doesn't become a second code beside it. Reconciliation keeps a documented code the data doesn't
    hold yet, so this is the only place that can still tell a person's code from a model's.
    """
    columns = {}
    for name, column in table_meta.columns.items():
        actual = _actual_values(db_inspector, table, name) if column.values else None
        known = set(actual or ()) | set(documented.columns[name].values if documented and name in documented.columns else ())
        if column.values and known:
            numeric = _is_numeric_column(db_inspector, table, name)
            values: Dict[str, ColumnValue] = {}
            for code, meaning in column.values.items():
                real = _data_value_for(code, known, numeric)
                values.setdefault(real if real is not None and (real == code or real not in column.values) else code, meaning)
            column = column.model_copy(update={"values": values})
        if actual is not None:
            invented = [c for c in column.values
                        if _data_value_for(c, known, _is_numeric_column(db_inspector, table, name)) is None
                        and not re.search(rf"(?<!\w){re.escape(c)}(?!\w)", prose_text)]
            if invented:
                warnings.append(f"{table}.{name}: the model made up the value(s) "
                                f"{', '.join(repr(c) for c in invented)} - ignored")
                column = column.model_copy(update={"values": {c: m for c, m in column.values.items() if c not in invented}})
        columns[name] = column
    return table_meta.model_copy(update={"columns": columns})


def _keep_authored(new: TableMeta, old: TableMeta) -> TableMeta:
    """``new`` plus everything ``old`` says that ``new`` doesn't: a synonym, unit or value typed by hand
    or taught from an answer is not in the prose, and regenerating from it must not lose it."""

    def phrases(ours: List[str], theirs: List[str]) -> List[str]:
        said = {p.strip().lower() for p in ours}
        return ours + [p for p in theirs if p.strip().lower() not in said]

    def chosen(column: ColumnMeta, field: str) -> bool:
        """Whether the model set this field itself (an explicit false or 0 counts; blank text doesn't)."""
        value = getattr(column, field)
        return field in column.model_fields_set and not (isinstance(value, str) and not value.strip())

    columns = dict(new.columns)
    for name, was in old.columns.items():
        now = columns.get(name) or ColumnMeta()
        values = dict(now.values)
        for code, meaning in was.values.items():
            ours = values.get(code)
            if ours is None:
                values[code] = meaning
                continue
            label = meaning.label if ours.label == code and meaning.label != code else ours.label  # code-only label: typed one stays
            values[code] = ours.model_copy(update={"label": label, "synonyms": phrases(ours.synonyms, meaning.synonyms)})
        columns[name] = now.model_copy(update={
            "synonyms": phrases(now.synonyms, was.synonyms), "values": values,
            **{f: getattr(was, f) for f in ("description", "semantic_type", "unit", "pii", "default_time_column")
               if not chosen(now, f)}})
    # At most one time column per table: the model's own choice wins.
    flagged = [n for n, c in columns.items() if c.default_time_column]
    keep = next((n for n in flagged if n in new.columns and new.columns[n].default_time_column), flagged[0] if flagged else None)
    for n in flagged:
        if n != keep:
            columns[n] = columns[n].model_copy(update={"default_time_column": False})
    return new.model_copy(update={
        "columns": columns, "synonyms": phrases(new.synonyms, old.synonyms), "tags": phrases(new.tags, old.tags),
        "description": new.description or old.description, "grain": new.grain or old.grain})


def _keep_typed_database(new: DatabaseMeta, old: DatabaseMeta) -> DatabaseMeta:
    """``new`` plus the glossary terms it doesn't mention, and the rules and conventions it leaves out."""
    said = {t.term.strip().lower() for t in new.glossary}
    return new.model_copy(update={
        "description": new.description or old.description,
        "glossary": new.glossary + [t for t in old.glossary if t.term.strip().lower() not in said],
        "rules": new.rules or old.rules,
        "conventions": new.conventions or old.conventions})


def regenerate_structured(
    prose: Prose,
    llm: Any,
    db_inspector: DatabaseInspector,
    existing: Optional[Metadata] = None,
) -> Tuple[Metadata, List[str]]:
    """Parse the prose sections into structured metadata via the LLM.

    One LLM call per unit - the database, each named table, relationships, and
    examples - mirroring ``draft_metadata`` so a single bad response costs one
    stanza rather than the whole document. A section with no prose is *not*
    regenerated: its block is copied verbatim from ``existing``, which is what
    lets a legacy hand-authored file survive a Save untouched.

    The result is deliberately **RAW** - not reconciled, except that a value code found in neither the data
    nor the prose is left out. ``reconcile()`` remains
    the single gate that enforces the additive-never-authoritative guarantee, so
    the LLM here only ever *proposes*; nothing it returns is trusted until it has
    been checked against the live schema.

    Args:
        prose: The canonical prose to parse
        llm: An object exposing ``parse_prose_to_metadata(section, prose_text,
            schema_hint, table=None) -> dict`` (LLMQueryTranslator, or a stub)
        db_inspector: A connected, ideally profiled inspector, for schema hints
        existing: Previously loaded structured metadata, for section preservation

    Returns:
        (raw structured metadata, human-readable warnings)
    """
    # Local import: context imports metadata at module load, so importing it at
    # the top here would be a cycle.
    from . import context

    existing = existing or Metadata()
    warnings: List[str] = []

    def parse(section: str, text: str, hint: str, table: Optional[str] = None) -> Any:
        try:
            return llm.parse_prose_to_metadata(section, text, hint, table=table)
        except Exception as e:
            label = f"table '{table}'" if table else section
            warnings.append(f"{label} prose: the model call failed ({e}) - kept as it was")
            return {}

    # Database-wide context.
    if prose.database:
        hint = context.schema_hint_for_db(db_inspector)
        raw = parse("database", prose.database, hint)
        if not raw:
            warnings.append("database prose: the model returned nothing usable - kept as it was")
            database = existing.database
        else:
            try:
                database = _keep_typed_database(DatabaseMeta.model_validate(raw), existing.database)
            except Exception as e:
                warnings.append(f"database prose: couldn't read the model output ({e})")
                database = existing.database
    else:
        database = existing.database

    # One call per table named in the prose.
    tables: Dict[str, TableMeta] = {}
    for name, text in prose.tables.items():
        hint = context.schema_hint_for_table(db_inspector, name)
        raw = parse("table", text, hint, table=name)
        if not raw:
            warnings.append(f"table '{name}' prose: the model returned nothing usable - kept as it was")
            tables[name] = existing.table(name)
            continue
        try:
            parsed = _without_invented_values(TableMeta.model_validate(raw), name, text, db_inspector, warnings,
                                              existing.table(name))
            tables[name] = _keep_authored(parsed, existing.table(name))
        except Exception as e:
            warnings.append(f"table '{name}' prose: couldn't read the model output ({e})")
            tables[name] = existing.table(name)
    # Preserve structured blocks for tables the prose doesn't mention.
    for name, table_meta in existing.tables.items():
        if name not in prose.tables:
            tables[name] = table_meta

    if prose.relationships:
        hint = context.schema_hint_for_db(db_inspector)
        reply = parse("relationships", prose.relationships, hint)
        if reply:
            relationships = _coerce_relationships(reply, warnings)
            typed = {r.key: r for r in existing.relationships}
            relationships = [  # what the reply leaves out of an edge it names stays as typed
                r.model_copy(update={f: getattr(typed[r.key], f) for f in ("note", "cardinality")
                                     if not getattr(r, f) and r.key in typed}) for r in relationships]
            relationships += [r for r in existing.relationships if r.key not in {n.key for n in relationships}]
        else:
            warnings.append("relationships prose: the model returned nothing usable - kept as it was")
            relationships = existing.relationships
    else:
        relationships = existing.relationships

    if prose.examples:
        hint = context.schema_hint_for_db(db_inspector)
        reply = parse("examples", prose.examples, hint)
        if reply:
            examples = _coerce_examples(reply, warnings)
            said = {e.question.strip().lower() for e in examples}
            examples += [e for e in existing.examples if e.question.strip().lower() not in said]
        else:
            warnings.append("examples prose: the model returned nothing usable - kept as it was")
            examples = existing.examples
    else:
        examples = existing.examples

    structured = Metadata(
        version=SUPPORTED_VERSION,
        database=database,
        tables=tables,
        relationships=relationships,
        examples=examples,
    )
    return structured, warnings


# --------------------------------------------------------------------------- #
# Writing the sidecar (comment-preserving round-trip)
# --------------------------------------------------------------------------- #

def _new_yaml() -> YAML:
    """A round-trip YAML configured to preserve comments and not wrap scalars."""
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096  # don't line-wrap long descriptions
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _prose_to_yaml(prose: Prose) -> CommentedMap:
    """Render the prose block, each section as a literal (`|`) scalar."""
    block = CommentedMap()
    if prose.database:
        block["database"] = LiteralScalarString(prose.database)
    if prose.tables:
        tables = CommentedMap()
        for name, text in prose.tables.items():
            tables[name] = LiteralScalarString(text)
        block["tables"] = tables
    if prose.relationships:
        block["relationships"] = LiteralScalarString(prose.relationships)
    if prose.examples:
        block["examples"] = LiteralScalarString(prose.examples)
    return block


def _generated_stamp(prose: Prose, model: Optional[str]) -> CommentedMap:
    """The provenance block that ties structured output to the prose it came from."""
    stamp = CommentedMap()
    stamp["from_prose_digest"] = prose_digest(prose)
    stamp["model"] = model or ""
    stamp["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return stamp


def write_document(
    path: Path,
    prose: Prose,
    structured: Metadata,
    *,
    source_name: str,
    model: Optional[str] = None,
) -> None:
    """Write a prose-canonical sidecar, preserving anything hand-authored.

    Prose is written as the canonical ``prose:`` block. Derived structured blocks
    are rewritten **only for sections that have prose** - a section left blank in
    the prose keeps whatever is on disk, comments and all, so opening and saving a
    legacy file never wipes its hand-authored blocks. Comment/key preservation is
    what ``ruamel.yaml`` buys us over the hand-rolled scaffold writer.

    Args:
        path: Sidecar path (next to the source/workbook, not the temp database)
        prose: The canonical prose to persist
        structured: Raw structured metadata from ``regenerate_structured``
        source_name: For the header comment on a freshly created file
        model: Model name recorded in the ``_generated`` provenance stamp
    """
    yaml_rt = _new_yaml()

    doc: Optional[CommentedMap] = None
    if path.is_file():
        try:
            loaded = yaml_rt.load(path.read_text(encoding="utf-8"))
        except Exception as e:
            # Starting over would lose the rest of the file.
            raise MetadataError(f"could not read {path.name}, so nothing was written: {e}")
        if isinstance(loaded, CommentedMap):
            doc = loaded
        elif loaded is not None:
            raise MetadataError(f"{path.name}: expected a YAML mapping at the top level - nothing was written")

    if doc is None:
        doc = CommentedMap()
        doc.yaml_set_start_comment(
            f"Metadata for {source_name}\n"
            "PROSE IS CANONICAL. Edit the `prose:` blocks below; the structured\n"
            "blocks are generated from prose and reconciled against the real schema.\n"
            "Save adds to them and keeps the synonyms, units and values typed by hand.\n"
        )

    written: Dict[str, Any] = {}  # what this call means to put in the file, by section

    doc["version"] = SUPPORTED_VERSION
    doc["prose"] = _prose_to_yaml(prose)
    doc["_generated"] = _quoted(_generated_stamp(prose, model))
    written["version"], written["prose"], written["_generated"] = (_plain(doc[k]) for k in ("version", "prose", "_generated"))

    dumped = structured.model_dump(by_alias=True, exclude_defaults=True)
    if prose.database:
        doc["database"] = _quoted(dumped.get("database", {}))
        written["database"] = _plain(doc["database"])
    table_names: List[str] = []
    if prose.tables:
        table_blocks = doc.get("tables")
        if not isinstance(table_blocks, CommentedMap):
            table_blocks = CommentedMap()
            doc["tables"] = table_blocks
        dumped_tables = dumped.get("tables", {})
        for name in prose.tables:
            if name in dumped_tables:
                block = dumped_tables[name]
                if isinstance(table_blocks.get(name), dict):
                    block = _carry_unknown(table_blocks[name], block, TableMeta)
                table_blocks[name] = _quoted(block)
                table_names.append(name)
    if prose.relationships:
        doc["relationships"] = _quoted(dumped.get("relationships", []))
        written["relationships"] = _plain(doc["relationships"])
    if prose.examples:
        doc["examples"] = _quoted(dumped.get("examples", []))
        written["examples"] = _plain(doc["examples"])

    stream = io.StringIO()
    yaml_rt.dump(doc, stream)
    text = stream.getvalue()
    _check_reads_back(path, text, written, {n: _plain(doc["tables"][n]) for n in table_names})
    path.write_text(text, encoding="utf-8")


def _plain(node: Any) -> Any:
    """``node`` as plain dicts, lists and strings, whatever round-trip types it carries."""
    if isinstance(node, dict):
        return {_plain(k): _plain(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_plain(i) for i in node]
    if isinstance(node, str):
        return str(node)
    return node


def _quoted(node: Any) -> Any:
    """``node`` with every string that PyYAML (YAML 1.1) would read as something else written in quotes.

    ruamel writes YAML 1.2, where ``No``, ``on`` and ``12:30`` are plain text; the loader here is 1.1.
    """
    if isinstance(node, dict):
        return {_quoted(k): _quoted(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_quoted(i) for i in node]
    if isinstance(node, str) and not isinstance(node, ScalarString):
        try:
            same = yaml.safe_load(node) == node
        except (yaml.YAMLError, ValueError):
            same = False
        return node if same else SingleQuotedScalarString(node)
    return node


def _carry_unknown(old: Any, new: Dict[str, Any], model: Any) -> Dict[str, Any]:
    """``new`` plus the keys of ``old`` the metadata doesn't use, so a rewrite doesn't erase them."""
    known = _known_keys(model)
    out = dict(new)
    for key, value in old.items():
        if str(key) not in known:
            out[str(key)] = _plain(value)
    for key, sub_model in (("columns", ColumnMeta), ("values", ColumnValue)):
        if isinstance(new.get(key), dict) and isinstance(old.get(key), dict):
            out[key] = {
                name: _carry_unknown(old[key][name], entry, sub_model)
                if isinstance(old[key].get(name), dict) and isinstance(entry, dict) else entry
                for name, entry in new[key].items()}
    return out


def _check_reads_back(path: Path, text: str, written: Dict[str, Any], tables: Dict[str, Any]) -> None:
    """Refuse to write a file whose new parts the loader would read differently from what was meant."""
    try:
        back = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as e:
        raise MetadataError(f"{path.name}: what would be written can't be read back ({e}) - nothing was written")
    for section, meant in written.items():
        if back.get(section) != meant:
            raise MetadataError(f"{path.name}: `{section}` would not read back the same - nothing was written")
    for name, meant in tables.items():
        if (back.get("tables") or {}).get(name) != meant:
            raise MetadataError(f"{path.name}: table {name!r} would not read back the same - nothing was written")


# --------------------------------------------------------------------------- #
# Scaffolding a new file
# --------------------------------------------------------------------------- #

#: Values at or below this length are treated as codes worth documenting. It
#: separates 'CA' and 'S' - which mean nothing without a dictionary - from
#: 'San Francisco', which needs no explanation.
CODE_VALUE_MAX_LENGTH = 4

#: Cap on codes pre-filled into a scaffold's `values:` block, so a column with
#: fifty categories doesn't bury the rest of the file.
SCAFFOLD_MAX_VALUES = 20


def _yaml_scalar(value: Optional[str]) -> str:
    """Render a string as a double-quoted YAML scalar, always safely.

    Hand-rolled rather than `yaml.safe_dump`ed because the scaffold's value is
    largely in its comments, and safe_dump strips those - and pulling in a
    round-tripping YAML library for one fixed-shape document isn't worth it.
    """
    text = (value or "").replace("\\", "\\\\").replace('"', '\\"')
    text = text.replace("\n", " ").strip()
    return f'"{text}"'


def _scaffold_values_block(
    codes: List[str], drafted: Dict[str, str], indent: str
) -> List[str]:
    """Pre-fill a `values:` block with the real codes, awaiting their meanings."""
    shown = codes[:SCAFFOLD_MAX_VALUES]
    lines = [f"{indent}values:"]
    for code in shown:
        lines.append(f"{indent}  {_yaml_scalar(code)}: {_yaml_scalar(drafted.get(code))}")
    if len(codes) > len(shown):
        lines.append(f"{indent}  # ... and {len(codes) - len(shown)} more value(s) in the data")
    return lines


def build_scaffold(
    db_inspector: DatabaseInspector,
    source_name: str,
    drafts: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """Generate a starter metadata file for a database, as YAML text.

    Nobody hand-writes several hundred lines of YAML from a blank page, so the
    structure and the parts that can be read from the database - every table,
    every column, and the actual codes in each categorical column - are filled
    in already, leaving the meanings to be typed in.

    A freshly generated scaffold loads with zero warnings: blanks are empty
    strings, and anything speculative is emitted as a comment.

    Args:
        db_inspector: A connected, ideally profiled inspector
        source_name: Name of the file being documented, for the header comment
        drafts: Optional per-table LLM drafts from LLMQueryTranslator.draft_metadata

    Returns:
        The YAML document
    """
    drafts = drafts or {}
    lines = [
        f"# Metadata for {source_name}",
        "#",
        "# Everything here is optional and additive. It adds meaning on top of the",
        "# real schema and can never override it: types and keys always come from the",
        "# database. A `values:` entry labels a code; one the data doesn't hold yet is",
        "# kept and shown to the model as \"not in the data yet\".",
        "# A table or column that isn't in the database is ignored with a warning at",
        "# startup - run the `metadata` command to see them.",
        "#",
        "# Fill in what matters and delete the rest. Empty entries are ignored.",
        "",
        f"version: {SUPPORTED_VERSION}",
        "",
        "prose:",
        "  # Canonical, free-form metadata. Write plain prose or bulleted lists here",
        "  # and regenerate the structured blocks below from it (the web editor's Save,",
        "  # or `sql-browser --regenerate-metadata`). Leave this empty to hand-author",
        "  # the structured blocks directly, exactly as before.",
        "  #",
        "  # database: |",
        "  #   What this data is; storage conventions worth stating up front.",
        "  # tables: {}",
        "  # relationships: |",
        "  # examples: |",
        "",
        "database:",
        "  description: \"\"",
        "  conventions: {}",
        "    # How values are stored, when it isn't obvious from the type:",
        "    # currency: \"amounts are in minor units (cents) - divide by 100\"",
        "    # dates: \"ISO-8601 strings in TEXT columns\"",
        "  glossary: []",
        "    # Terms the user will say that the schema doesn't define:",
        "    # - term: \"active customer\"",
        "    #   means: \"placed an order in the trailing 12 months\"",
        "  rules: []",
        "    # Instructions applied to every generated query:",
        "    # - \"Exclude rows where is_test = 1 unless the user asks for test data.\"",
        "",
        "tables:",
        # (examples: goes after tables: below, so it reads after the schema it
        # refers to - see the block appended at the end of this scaffold.)
    ]

    for table in db_inspector.get_tables():
        draft = drafts.get(table, {})
        draft_columns = draft.get("columns") or {}
        column_profiles = db_inspector.profile.get(table, {})

        lines.append(f"  {table}:")
        lines.append(f"    description: {_yaml_scalar(draft.get('description'))}")
        lines.append(f"    grain: {_yaml_scalar(draft.get('grain'))}")
        synonyms = draft.get("synonyms") or []
        if isinstance(synonyms, list) and synonyms:
            rendered = ", ".join(_yaml_scalar(str(s)) for s in synonyms[:3])
            lines.append(f"    synonyms: [{rendered}]")
        else:
            lines.append("    synonyms: []")
        lines.append("    columns:")

        for col in db_inspector.get_table_schema(table):
            name = col["name"]
            column_draft = draft_columns.get(name) or {}
            if not isinstance(column_draft, dict):
                column_draft = {}

            lines.append(f"      {name}:")
            lines.append(
                f"        description: {_yaml_scalar(column_draft.get('description'))}"
            )

            profile = column_profiles.get(name)
            drafted_values = column_draft.get("values")
            drafted_values = (
                {str(k): str(v) for k, v in drafted_values.items()}
                if isinstance(drafted_values, dict)
                else {}
            )
            if profile and profile.get("type") == "enum":
                codes = [str(v) for v in profile["values"]]
                looks_coded = all(len(c) <= CODE_VALUE_MAX_LENGTH for c in codes)
                if codes and (looks_coded or drafted_values):
                    lines += _scaffold_values_block(codes, drafted_values, "        ")

    lines += [
        "",
        "relationships:",
        "  # Foreign keys declared in the database are read automatically, so list",
        "  # only the joins it doesn't declare - which for a spreadsheet is all of",
        "  # them. Both sides must be real columns, in table.column form:",
        "  #",
        "  # - from: orders.customer_id",
        "  #   to: customers.id",
        "  #   cardinality: many_to_one",
        "",
        "examples: []",
        "  # Curated question -> SQL pairs, shown to the model as demonstrations",
        "  # rather than described in prose - the single biggest quality lever for",
        "  # a small local model. Anything whose SQL doesn't match the schema is",
        "  # dropped at load time, same as everything else here:",
        "  #",
        "  # - question: how many orders shipped last month",
        "  #   sql: |",
        "  #     SELECT COUNT(*) FROM orders",
        "  #     WHERE status = 'shipped'",
        "  #       AND order_date >= date('now', 'start of month', '-1 month')",
        "  #       AND order_date <  date('now', 'start of month')",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Lookup used by the query corrector
# --------------------------------------------------------------------------- #

def _codes_matching(values: Dict[str, ColumnValue], needle: str) -> List[str]:
    """Return every code whose label or a synonym equals `needle`, lowercased."""
    matches = []
    for code, meaning in values.items():
        if meaning.label.strip().lower() == needle or any(
            synonym.strip().lower() == needle for synonym in meaning.synonyms
        ):
            matches.append(code)
    return matches


def is_documented(metadata: Optional[Metadata], table: str, column: str, value: str) -> bool:
    """Whether the metadata names this exact code, in the data yet or not."""
    return metadata is not None and value in metadata.column(table, column).values


def resolve_label(
    metadata: Optional[Metadata], table: str, column: str, value: str
) -> Optional[str]:
    """Translate a human label into the code stored in the column.

    Lets a model's plausible-but-wrong ``status = 'shipped'`` be repaired to
    ``status = 'S'`` deterministically. Without this, the value corrector can
    only offer the user a list of opaque codes to choose between - which needs
    the very knowledge the metadata file exists to record.

    Resolves only when exactly one code matches. A label or synonym claimed by
    two codes is genuinely ambiguous, and picking one would silently rewrite the
    query to a value that is valid - so nothing downstream would flag it - but
    quite possibly not what was meant. Better to leave the literal alone and let
    the existing value-mismatch path ask.

    Args:
        metadata: Reconciled metadata, or None
        table: Table the column belongs to
        column: Column being filtered
        value: The literal the LLM guessed

    Returns:
        The real code, or None if the value matches no label or several
    """
    if metadata is None:
        return None

    values = metadata.column(table, column).values
    if not values:
        return None

    matches = _codes_matching(values, value.strip().lower())
    if len(matches) > 1:  # a code the data doesn't hold can't be what the question means
        matches = [m for m in matches if values[m].in_data] or matches
    if len(matches) == 1:
        return matches[0]
    if matches:
        logger.debug(
            f"Not resolving {table}.{column} = {value!r}: ambiguous between "
            f"{', '.join(repr(m) for m in matches)}"
        )
    return None

# Made with Bob
