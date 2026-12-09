"""
human_eyes.registries — Loaders for the catalogue, judgement and vocabulary registries.

patterns.json is the catalogue (patterns.schema.json; catalogue_tree.py): categories, each
holding patterns, each holding tests. The audit report reads it by test: `test_for(test_id)`
gives a test's category, `name`, severity and `what_to_do` as the catalogue holds them, and
`tests_of_check(check_id)` the tests an engine check reports for, in the catalogue's order.

Detection data is not stored here: the catalogue generates every pattern's Detection block
deterministically (owner ruling 2026-08-24).

Loader fails fast on schema violations with field name and offending test id.
"""

import importlib.util
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import code_labels

PATTERNS_PATH = SCRIPT_DIR / "patterns.json"
VOCABULARY_PATH = SCRIPT_DIR / "vocabulary.json"

VALID_SEVERITIES = {"hard_fail", "strong_warning", "context_warning"}

REQUIRED_JUDGEMENT_FIELDS = code_labels.REQUIRED_JUDGEMENT_FIELDS
VALID_JUDGEMENT_SCHEMA_TYPES = code_labels.VALID_JUDGEMENT_SCHEMA_TYPES

_JUDGEMENT_CACHE = None
_TREE_CACHE = None
_TESTS_CACHE = None
_VOCABULARY_CACHE = None


VALID_EDITOR_CATEGORIES = code_labels.VALID_EDITOR_CATEGORIES


def _validate_editor_category(check_id, record):
    """Shape validation for the required editor_category field: the PRODUCT.md
    category (word or phrase, structure, whole text or manual). Nothing in the
    data says anything about removal (removal ruling of 2026-09-12), so the old removal fields are defects.
    """
    category = record.get("editor_category")
    if not isinstance(category, str) or category not in VALID_EDITOR_CATEGORIES:
        raise ValueError(
            f"patterns.json[{check_id!r}].editor_category: {category!r} not in {VALID_EDITOR_CATEGORIES}"
        )
    for stale in code_labels.STALE_REMOVAL_FIELDS:
        if stale in record:
            raise ValueError(
                f"patterns.json[{check_id!r}].{stale}: "
                "removed by the Removal ruling of 2026-09-12"
            )


def _normalise_apostrophes(value):
    return value.replace("\u2019", "'")


def _validate_word_swaps(check_id, record):
    """The rule on word_swaps that its schema cannot state: a record's frame, when it has one, is the
    phrase the edit covers and contains its own watched key (apostrophe spelling aside). The shape of
    the map and of each record, and each part's length and characters, are patterns.schema.json's,
    checked when the catalogue loads. Whether a key is genuinely a word the check's detector watches
    is validated against the extracted check data in the app build.
    """
    swaps = record.get("word_swaps")
    if not isinstance(swaps, dict):
        return
    for key, entries in swaps.items():
        for entry in entries:
            frame = entry["frame"]
            if frame is not None and _normalise_apostrophes(key.lower()) not in _normalise_apostrophes(frame.lower()):
                raise ValueError(
                    f"patterns.json[{check_id!r}].word_swaps[{key!r}]: "
                    f"frame {frame!r} does not contain its own key"
                )


def _catalogue_helpers():
    """catalogue_tree.py beside this file, whatever sys.path holds (direct CLI,
    package import, or a module loaded by file path in tests)."""
    module = sys.modules.get("catalogue_tree")
    if module is not None and Path(getattr(module, "__file__", "")).resolve() == SCRIPT_DIR / "catalogue_tree.py":
        return module
    spec = importlib.util.spec_from_file_location("catalogue_tree", SCRIPT_DIR / "catalogue_tree.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["catalogue_tree"] = module
    spec.loader.exec_module(module)
    return module


def _validated_tree():
    """The catalogue file, read and validated once (catalogue_tree.load); every loader below projects from it."""
    global _TREE_CACHE
    if _TREE_CACHE is None:
        _TREE_CACHE = _catalogue_helpers().load(PATTERNS_PATH, resolve_word_swaps=False)
    return _TREE_CACHE


def load_catalogue_tree(*, resolve_word_swaps=True):
    """A copy of the validated catalogue, with shared word_swaps expanded unless the caller needs their source."""
    return _catalogue_helpers().with_same_text(_validated_tree(), resolve_word_swaps=resolve_word_swaps)


def catalogue_tests():
    """By test id, in the catalogue's order: the test's check, its category's `name`, and the fields the
    report shows (`name`, `severity`, `what_to_do`), read from the validated catalogue. The editor rules of
    every test an engine check reports for are checked here as well. Cached after first call."""
    global _TESTS_CACHE
    if _TESTS_CACHE is None:
        helpers = _catalogue_helpers()
        agents = {record["id"] for record in load_judgement()["records"]}
        tests = {}
        for category, _pattern, test in helpers.tests_of(_validated_tree()):
            check = helpers.check_of(test)
            if check not in agents:
                _validate_word_swaps(test["id"], test)
                _validate_editor_category(test["id"], test)
            tests[test["id"]] = {"id": test["id"], "check": check, "category": category["name"],
                                 "name": test["name"], "severity": test["severity"], "what_to_do": test["what_to_do"]}
        _TESTS_CACHE = tests
    return _TESTS_CACHE


def test_for(test_id):
    """One test as the report shows it: its id, check, category name, `name`, `severity` and `what_to_do`.
    Raises KeyError for an id the catalogue does not hold."""
    tests = catalogue_tests()
    if test_id not in tests:
        raise KeyError(f"Unknown test id {test_id!r}")
    return tests[test_id]


def tests_of_check(check_id):
    """The tests an engine check reports for, in the catalogue's order: one for most checks, several for a
    check whose tests split. Raises KeyError for a check the catalogue does not hold."""
    found = [test for test in catalogue_tests().values() if test["check"] == check_id]
    if not found:
        raise KeyError(f"Unknown check id {check_id!r}")
    return found


def category_of_check(check_id):
    """The `name` of the catalogue category that holds a check's tests."""
    return tests_of_check(check_id)[0]["category"]


def check_name(check_id):
    """A check's catalogue name: its test's `name`, or for a check whose tests split, the `name` of the pattern
    that holds them (PD-425)."""
    helpers = _catalogue_helpers()
    for _category, pattern, test in helpers.tests_of(_validated_tree()):
        if helpers.check_of(test) == check_id:
            return helpers.check_name(test, pattern)
    raise KeyError(f"Unknown check id {check_id!r}")


def category_names():
    """The catalogue's category names, in its order."""
    return [category["name"] for category in _validated_tree()["categories"]]


def test_order():
    """By test id, its place in the catalogue's order."""
    return {test_id: index for index, test_id in enumerate(catalogue_tests())}


def load_judgement():
    """The questions put to an AI agent, read from the catalogue and validated. Cached after first call."""
    global _JUDGEMENT_CACHE
    if _JUDGEMENT_CACHE is None:
        data = _catalogue_helpers().judgement_of(load_catalogue_tree())
        _validate_judgement(data)
        _JUDGEMENT_CACHE = data
    return _JUDGEMENT_CACHE


def _validate_judgement(data):
    if not isinstance(data, dict):
        raise ValueError(
            f"agent questions: top-level must be a mapping, got {type(data).__name__}"
        )
    if data.get("schema_version") != "1":
        raise ValueError(
            f"agent questions.schema_version: expected '1', got {data.get('schema_version')!r}"
        )
    records = data.get("records")
    if not isinstance(records, list) or not records:
        raise ValueError("agent questions: must be a non-empty list")
    seen = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise ValueError(
                f"agent questions[{index}]: record must be a dict, got {type(record).__name__}"
            )
        item_id = record.get("id", f"<record {index}>")
        missing = REQUIRED_JUDGEMENT_FIELDS - set(record)
        if missing:
            raise ValueError(
                f"agent question[{item_id!r}]: missing required field(s) {sorted(missing)}"
            )
        if item_id in seen:
            raise ValueError(f"agent question[{item_id!r}]: duplicate id")
        seen.add(item_id)
        if record["severity"] not in VALID_SEVERITIES:
            raise ValueError(
                f"agent question[{item_id!r}].severity: {record['severity']!r} not in {sorted(VALID_SEVERITIES)}"
            )
        answer_schema = record["answer_schema"]
        if not isinstance(answer_schema, dict):
            raise ValueError(
                f"agent question[{item_id!r}].answer_schema: must be a dict"
            )
        schema_type = answer_schema.get("type")
        if schema_type not in VALID_JUDGEMENT_SCHEMA_TYPES:
            raise ValueError(
                f"agent question[{item_id!r}].answer_schema.type: "
                f"{schema_type!r} not in {sorted(VALID_JUDGEMENT_SCHEMA_TYPES)}"
            )


def judgement_for(item_id):
    """Look up an agent-judgement record by id."""
    judgement = load_judgement()
    for record in judgement.get("records", []):
        if record.get("id") == item_id:
            return record
    raise KeyError(f"Unknown agent-judgement id {item_id!r}")


def agent_advice_for(item_id):
    """The `advice` line of the agent-judged test `item_id`: its one record's `line`, which the audit shows in
    front of the agent's reason (PD-395). None for an id that is no catalogue test, such as the rewrite comparison."""
    for _, _, test in _catalogue_helpers().tests_of(_validated_tree()):
        if test["id"] == item_id:
            (record,) = test["advice"]
            return record["line"]
    return None


def severity_of(check_id):
    """A check's severity: its tests', which the catalogue holds the same on every test of one check."""
    severities = {test["severity"] for test in tests_of_check(check_id)}
    if len(severities) != 1:
        raise ValueError(f"tests of {check_id!r} differ in severity: {sorted(severities)}")
    return severities.pop()


# ---------------------------------------------------------------------------
# vocabulary.json — user-facing strings + prose templates.
# ---------------------------------------------------------------------------


def load_vocabulary():
    """Load and validate vocabulary.json. Cached after first call."""
    global _VOCABULARY_CACHE
    if _VOCABULARY_CACHE is None:
        data = json.loads(VOCABULARY_PATH.read_text())
        if not isinstance(data, dict):
            raise ValueError(
                "vocabulary.json: top-level must be a mapping, got "
                f"{type(data).__name__}"
            )
        if data.get("schema_version") != "1":
            raise ValueError(
                f"vocabulary.json.schema_version: expected '1', got "
                f"{data.get('schema_version')!r}"
            )
        _VOCABULARY_CACHE = data
    return _VOCABULARY_CACHE


def _resolve_vocab_path(key):
    """Resolve a dotted key (e.g. 'signal_stacking_status.triggered') to a value.

    Raises KeyError with the full key path on miss so callers can localise
    the typo.
    """
    vocab = load_vocabulary()
    parts = key.split(".")
    node = vocab
    for index, part in enumerate(parts):
        if not isinstance(node, dict) or part not in node:
            covered = ".".join(parts[:index]) or "<root>"
            available = sorted(node.keys()) if isinstance(node, dict) else []
            raise KeyError(
                f"vocabulary.json[{key!r}]: missing at {covered}; "
                f"available keys at that level: {available}"
            )
        node = node[part]
    return node


def string_for(key, **placeholders):
    """Look up a vocabulary string and format placeholders into it.

    `key` is dotted (e.g. 'templates.summary_flagged'). Missing key fails
    fast with the full key path. Missing placeholder fails fast with the
    placeholder name and the template key.
    """
    template = _resolve_vocab_path(key)
    if not isinstance(template, str):
        raise TypeError(
            f"vocabulary.json[{key!r}]: expected string template, got "
            f"{type(template).__name__}"
        )
    try:
        return template.format(**placeholders)
    except KeyError as exc:
        missing = exc.args[0] if exc.args else "<unknown>"
        raise KeyError(
            f"vocabulary.json[{key!r}]: template references {{{missing}}} "
            f"but no value was supplied. Provided: {sorted(placeholders)}"
        ) from None


def severity_label(severity):
    """User-facing label for a severity tier."""
    return _resolve_vocab_path(f"severity_labels.{severity}")


def status_label(status):
    """User-facing label for a check status (clear/flagged/none)."""
    return _resolve_vocab_path(f"status_labels.{status}")

