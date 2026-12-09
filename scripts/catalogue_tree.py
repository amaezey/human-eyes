"""The catalogue file (patterns.json) in the agreed model's shape, and its loaders.

patterns.json holds the target model's authored fields only (U4.D1): `field_rules`,
`skips` (each kind of text a detector can set aside, and what it is, PD-372) and
`categories`, each category holding its patterns, each pattern its tests, each
test its detectors. Nothing points up; a parent is the array a node sits in. The
shape is `patterns.schema.json`; every load validates against it and against the
identity rules below.

The skill's audit report reads it by test (registries.test_for), the app build reads the
validated tree (validated_for_app), and the README table is built from it.
"""
from __future__ import annotations

import ast
import copy
import decimal
import fractions
import json
import math
import re
import sys
import unicodedata
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import code_labels

PATTERNS_PATH = SCRIPT_DIR / "patterns.json"
SCHEMA_PATH = SCRIPT_DIR / "patterns.schema.json"
GRADE_PATH = SCRIPT_DIR / "grade.py"
OUTSIDE_TESTS = ("rewrite_stance_drift",)

# The three fields an agent-judged test holds: its question, the answers it may give, and the answers that flag.
JUDGEMENT_FIELDS = code_labels.JUDGEMENT_FIELDS


def outside_judgements(grade=GRADE_PATH):
    """The rewrite comparison's record, read from grade.py, where it is written (REWRITE_STANCE_DRIFT).
    It is not a writing test, so the catalogue holds no test for it (PD-130)."""
    source = Path(grade).read_text(encoding="utf-8")
    start = source.find("\nREWRITE_STANCE_DRIFT = {")
    _require(start >= 0, "grade.py holds no REWRITE_STANCE_DRIFT record")
    end = source.index("\n}\n", start) + 2
    record = ast.literal_eval(source[start:end].split(" = ", 1)[1])
    _require(record["id"] in OUTSIDE_TESTS, "grade.py's rewrite comparison is not the outside test")
    return [{"id": record["id"], "test_id": None, "severity": record["severity"], "prompt": record["prompt"],
             "answer_schema": record["verdicts"], "flagged_when": record["flagged_when"]}]


def judgement_of(data, outside=None):
    """The questions put to an AI agent, as records: one per catalogue test that holds a prompt, in the
    catalogue's order, then the rewrite comparison (`outside`, by default grade.py's record)."""
    records = {}
    for _, _, test in tests_of(data):
        fields = [field for field in JUDGEMENT_FIELDS if field in test]
        _require(len(fields) in (0, len(JUDGEMENT_FIELDS)), "test holds some of prompt, verdicts and flagged_when, not all: " + test["id"])
        if not fields:
            continue
        codes = test["origin"]["source_patterns"]
        _require(len(codes) == 1, "an agent's test names one source pattern: " + test["id"])
        _require(check_of(test) not in records, "two tests hold one agent question: " + test["id"])
        records[check_of(test)] = {
            "id": check_of(test), "test_id": test["id"], "severity": test["severity"],
            "prompt": test["prompt"], "answer_schema": test["verdicts"], "flagged_when": test["flagged_when"]}
    for record in (outside_judgements() if outside is None else outside):
        _require(record["id"] not in records, "the rewrite comparison is not a writing test")
        records[record["id"]] = dict(record)
    return {"schema_version": "1", "records": list(records.values())}


def with_parameter_values(data, thresholds):
    """A copy of the catalogue with each parameter's number read from grade.PARAMETER_VALUES
    (`thresholds`, by check id and key), for readers that show the number."""
    data = copy.deepcopy(data)
    for _, _, test in tests_of(data):
        table = thresholds.get(check_of(test)) or {}
        for detector in test["detectors"]:
            for parameter in detector["parameters"]:
                _require(parameter["key"] in table, f"PARAMETER_VALUES has no {parameter['key']} for {check_of(test)}")
                parameter["value"] = table[parameter["key"]]
                parameter.update(meaning=parameter.pop("meaning"))
    return data


def _require(condition, message):
    if not condition:
        raise ValueError("catalogue: " + message)


# The largest integer every reader (Python, and the app's JavaScript) holds exactly.
MAX_SAFE_INTEGER = 2 ** 53 - 1


def _unique_members(pairs):
    members = {}
    for key, value in pairs:
        _require(key not in members, f"an object repeats the member {key!r}")
        members[key] = value
    return members


def _no_constant(token):
    raise ValueError(f"catalogue: {token} is not a JSON number")


def _exact_integer(token):
    value = int(token)
    _require(abs(value) <= MAX_SAFE_INTEGER, f"the integer {token} is outside the exactly held range")
    return value


def _exact_number(token):
    """A JSON fraction or exponent token, as a float only when the float is the same number written the
    same way: nothing that rounds, overflows to infinity or underflows to zero passes."""
    value = float(token)
    _require(math.isfinite(value) and decimal.Decimal(repr(value)) == decimal.Decimal(token),
             f"the number {token} does not survive reading as a float")
    return value


def _text_errors(text, where):
    for character in text:
        point = ord(character)
        if 0xD800 <= point <= 0xDFFF:
            return [f"{where}: holds the unpaired surrogate U+{point:04X}"]
        if (point < 0x20 and character not in "\t\n\r") or 0x7F <= point <= 0x9F:
            return [f"{where}: holds the control character U+{point:04X}"]
    return []


def value_errors(value, where="$", path=None):
    """Every place `value` is not plain JSON data that each reader holds exactly: an object with a key that is
    not text, a cycle, a value of another type, a number that is not finite or an integer outside the exactly
    held range, or text with an unpaired surrogate or a control character other than tab, line feed and
    carriage return. Applied to a decoded file and to an object supplied in memory alike."""
    path = set() if path is None else path
    if isinstance(value, str):
        return _text_errors(value, where)
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [] if abs(value) <= MAX_SAFE_INTEGER else [f"{where}: the integer {value} is outside the exactly held range"]
    if isinstance(value, float):
        return [] if math.isfinite(value) else [f"{where}: {value} is not a JSON number"]
    if not isinstance(value, (dict, list)):
        return [f"{where}: a {type(value).__name__} is not JSON data"]
    if id(value) in path:
        return [f"{where}: refers back to itself"]
    path.add(id(value))
    errors = []
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                errors.append(f"{where}: the key {key!r} is not text")
                continue
            errors += _text_errors(key, f"{where} key {key!r}")
            errors += value_errors(item, f"{where}.{key}", path)
    else:
        for index, item in enumerate(value):
            errors += value_errors(item, f"{where}[{index}]", path)
    path.discard(id(value))
    return errors


def read_json(raw, name):
    """One complete JSON value from `raw` (bytes, strict UTF-8), refusing what a lenient read would let through:
    invalid UTF-8, a repeated object member, NaN and infinity, a number that does not read exactly, trailing
    content, and text that value_errors refuses. The one reader for the catalogue, its schema and the files read
    beside them."""
    try:
        text = bytes(raw).decode("utf-8")
        value = json.loads(text, object_pairs_hook=_unique_members, parse_constant=_no_constant,
                           parse_int=_exact_integer, parse_float=_exact_number)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"catalogue: {name} is not strict JSON: {error}") from None
    errors = value_errors(value)
    _require(not errors, f"{name} is not strict JSON: " + "; ".join(errors[:10]))
    return value


def _read(path):
    return read_json(Path(path).read_bytes(), Path(path).name)


def slug(value):
    return re.sub(r"^-|-$", "", re.sub(r"[^a-z0-9]+", "-", value.lower()))


# ---------------------------------------------------------------------------
# Schema validation: the subset of JSON Schema 2020-12 that patterns.schema.json
# uses, so the skill needs no third-party package.

_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
# Keywords that say nothing about a value; every other keyword the evaluator meets must be one it checks.
_ANNOTATIONS = code_labels.SCHEMA_ANNOTATIONS
_CHECKED = code_labels.SCHEMA_CHECKED_KEYWORDS


def _type_ok(value, name):
    if name == code_labels.SCHEMA_TYPE_INT:
        return (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, float) and value.is_integer())
    if name == code_labels.SCHEMA_TYPE_NUM:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[name]) and not (name != code_labels.SCHEMA_TYPE_BOOL and isinstance(value, bool))


def json_identity(value):
    """A value under JSON equality: 1 and 1.0 are one number, true is not 1, and an object's member order does
    not count."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return (type(value).__name__, value)
    if isinstance(value, (int, float)):
        return ("number", fractions.Fraction(value))
    if isinstance(value, list):
        return ("array", tuple(json_identity(item) for item in value))
    return ("object", frozenset((key, json_identity(item)) for key, item in value.items()))


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def schema_errors(value, schema, root=None, where="$"):
    """Every place `value` breaks `schema`, as a list of strings. A keyword this evaluator does not check stops
    the evaluation, so a schema cannot hold a rule that nothing applies."""
    root = schema if root is None else root
    if isinstance(schema, bool):
        return [] if schema else [f"{where}: no value is allowed here"]
    unknown = set(schema) - _ANNOTATIONS - _CHECKED
    _require(not unknown, f"the schema uses {sorted(unknown)}, which the evaluator does not check")
    errors = []
    if "$ref" in schema:
        errors += schema_errors(value, root["$defs"][schema["$ref"].rsplit("/", 1)[-1]], root, where)
    for branch in schema.get("allOf", []):
        errors += schema_errors(value, branch, root, where)
    if "anyOf" in schema and not any(not schema_errors(value, branch, root, where) for branch in schema["anyOf"]):
        errors.append(f"{where}: matches none of the anyOf branches")
    if "oneOf" in schema:
        passing = [branch for branch in schema["oneOf"] if not schema_errors(value, branch, root, where)]
        if len(passing) != 1:
            errors.append(f"{where}: matches {len(passing)} of the oneOf branches, not 1")
    if "not" in schema and not schema_errors(value, schema["not"], root, where):
        errors.append(f"{where}: matches a shape it must not")
    if "if" in schema:
        branch = schema.get("then") if not schema_errors(value, schema["if"], root, where) else schema.get("else")
        if branch is not None:
            errors += schema_errors(value, branch, root, where)
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, n) for n in names):
            return errors + [f"{where}: expected {names}, got {type(value).__name__}"]
    if "const" in schema and json_identity(value) != json_identity(schema["const"]):
        errors.append(f"{where}: must be {schema['const']!r}")
    if "enum" in schema and json_identity(value) not in {json_identity(item) for item in schema["enum"]}:
        errors.append(f"{where}: {value!r} not in enum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{where}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{where}: {len(value)} characters, longer than {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{where}: {value!r} does not match {schema['pattern']}")
    if _number(value):
        exact = fractions.Fraction(value)
        for keyword, holds in (("minimum", lambda bound: exact >= bound), ("maximum", lambda bound: exact <= bound),
                               ("exclusiveMinimum", lambda bound: exact > bound), ("exclusiveMaximum", lambda bound: exact < bound)):
            if keyword in schema and not holds(fractions.Fraction(schema[keyword])):
                errors.append(f"{where}: breaks {keyword} {schema[keyword]}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{where}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{where}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems") and len({json_identity(item) for item in value}) != len(value):
            errors.append(f"{where}: items repeat")
        if "items" in schema:
            for i, item in enumerate(value):
                errors += schema_errors(item, schema["items"], root, f"{where}[{i}]")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{where}: missing {key}")
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errors.append(f"{where}: fewer than {schema['minProperties']} members")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errors.append(f"{where}: more than {schema['maxProperties']} members")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if "propertyNames" in schema:
                errors += schema_errors(key, schema["propertyNames"], root, f"{where} key {key!r}")
            if key in properties:
                errors += schema_errors(item, properties[key], root, f"{where}.{key}")
            else:
                errors += schema_errors(item, extra, root, f"{where}.{key}") if extra is not False else [f"{where}: unexpected field {key}"]
    return errors


# ---------------------------------------------------------------------------
# The catalogue itself.

def is_catalogue(data):
    return isinstance(data, dict) and isinstance(data.get("categories"), list) and "_meta" not in data


def check_name(test, pattern):
    """The name of the check a test belongs to, as the current-catalogue build and the app's flat records give it.

    A test of a check that does not split is named as its check. A split check's
    tests carry their own names (Decision 6, 7 November), and the check itself is
    named for the pattern that holds it (PD-425, 30 November): Abstract register
    for the tests of no-copula-avoidance.
    """
    return pattern["name"] if "/" in test["id"] else test["name"]


# What the code hands back for each measure kind (Measure.kind): the shape the gate and the assessment model check.
RETURNS_OF_KIND = code_labels.RETURNS_OF_KIND


def check_of(test):
    """The check a test belongs to: its id up to any '/<branch>' (a split check's tests add one). The engine
    reports findings under this id, and the conformance checks match on it."""
    return test["id"].partition("/")[0]


def tests_of(data):
    """(category, pattern, test) for every test, in file order."""
    return [(c, p, t) for c in data["categories"] for p in c["patterns"] for t in p["tests"]]


# Shared values name the test that stores them (PD-390).
_SAME_TEXT = re.compile(r"@same\[([a-z0-9_-]+(?:/[a-z0-9_]+)?)\]")


def _same_owner(ref, test_id, field, by_id):
    where = f"{test_id}.{field}"
    match = _SAME_TEXT.fullmatch(ref)
    _require(match is not None, f"{where}: a reference is the whole value, @same[<test id>]")
    named = by_id.get(match.group(1))
    _require(named is not None, f"{where}: {ref} names no test")
    _require(named["id"] != test_id, f"{where}: @same names its own test")
    return named


def _shared_word_swaps(by_id):
    """The maps named in word_swaps, indexed by the id of each test that names one."""
    shared = {}
    for test_id, test in by_id.items():
        ref = test["word_swaps"]
        if not isinstance(ref, str):
            continue
        named = _same_owner(ref, test_id, "word_swaps", by_id)
        where = f"{test_id}.word_swaps"
        _require(check_of(named) == check_of(test), f"{where}: {ref} names a different check")
        _require(isinstance(named["word_swaps"], dict), f"{where}: {ref} names a test with no word_swaps of its own")
        shared[test_id] = named["word_swaps"]
    return shared


def with_same_text(data, *, resolve_word_swaps=True):
    """A copy with @same references expanded. Build readers can keep the authored word_swaps."""
    data = copy.deepcopy(data)
    by_id = {test["id"]: test for _, _, test in tests_of(data)}

    resolved = {}
    for test in by_id.values():
        where = test["id"]
        keep = test["when_to_keep"]
        if isinstance(keep, str) and keep.startswith("@same["):
            named = _same_owner(keep, where, "when_to_keep", by_id)
            _require(isinstance(named["when_to_keep"], str) and not named["when_to_keep"].startswith("@same["),
                     f"{where}.when_to_keep: {keep} names a test with no text of its own")
            resolved[(where, "when_to_keep")] = named["when_to_keep"]
        lines = []
        for line in test["definitions"]:
            if line.startswith("@same["):
                named = _same_owner(line, where, "definitions", by_id)
                _require(named["definitions"] and not any(other.startswith("@same[") for other in named["definitions"]),
                         f"{where}.definitions: {line} names a test with no definitions of its own")
                lines += named["definitions"]
            else:
                lines.append(line)
        resolved[(where, "definitions")] = lines
    if resolve_word_swaps:
        for test_id, swaps in _shared_word_swaps(by_id).items():
            resolved[(test_id, "word_swaps")] = copy.deepcopy(swaps)
    for (where, field), value in resolved.items():
        by_id[where][field] = value
    return data


def scripted_tests(source):
    """Read the registered test IDs without importing grade.py, which loads this catalogue."""
    registry = next((node.value for node in ast.parse(source).body
                     if isinstance(node, ast.Assign)
                     and any(isinstance(target, ast.Name) and target.id == "TEST_RECORDS"
                             for target in node.targets)), None)
    _require(isinstance(registry, ast.Tuple), "grade.py has no TEST_RECORDS tuple")
    ids = []
    for entry in registry.elts:
        _require(isinstance(entry, ast.Call) and isinstance(entry.func, ast.Name)
                 and entry.func.id == "_test" and entry.args
                 and isinstance(entry.args[0], ast.Constant) and isinstance(entry.args[0].value, str),
                 "grade.py has a test declaration without a literal ID")
        ids.append(entry.args[0].value)
    _require(ids and len(ids) == len(set(ids)), "grade.py registers a test twice")
    return ids


def passage_key(text):
    """A passage as a reader sees it, for comparing two passages: one Unicode composition (NFC), one line
    ending, and no surrounding white space. The stored text is never changed."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


def passages_of(test):
    """(role, text) for each of a test's shown passages: its specimen.example, then every examples.before
    and examples.after, with the example's index when it has more than one."""
    yield "specimen.example", test["specimen"]["example"]
    many = len(test["examples"]) > 1
    for index, example in enumerate(test["examples"]):
        at = f"[{index}]" if many else ""
        yield f"examples{at}.before", example["before"]
        yield f"examples{at}.after", example["after"]


def duplicate_passages(data):
    """Each pair of shown passages that read the same, on two tests or in two roles of one test:
    ((test id, role), (test id, role)), first seen first."""
    seen, pairs = {}, []
    for _, _, test in tests_of(data):
        for role, text in passages_of(test):
            if not isinstance(text, str) or not text.strip():
                continue
            key = passage_key(text)
            if key in seen:
                pairs.append((seen[key], (test["id"], role)))
            else:
                seen[key] = (test["id"], role)
    return pairs


def validate(data, judgement=None, schema=None, scripted=None):
    """Validate the catalogue's shape and identities; return {check_id: (category, pattern)}.

    The value is checked as plain JSON data and against the schema before anything is read from it, the
    agent questions (`judgement`, by default worked out from `data` once it is valid) included.
    With the registered programmatic test IDs, a missing or unregistered test fails by name.
    """
    schema = _read(SCHEMA_PATH) if schema is None else schema
    errors = value_errors(data) or schema_errors(data, schema)
    _require(not errors, "patterns.json does not match patterns.schema.json: " + "; ".join(errors[:10]))
    judgement = judgement_of(data) if judgement is None else judgement
    ids = {"category": set(), "pattern": set(), "test": set(), "category slug": set(), "pattern slug": set()}
    placement, codes = {}, {}
    registered_tests = set(scripted or ())
    programmatic_ids = set()
    question_tests = {}

    def once(kind, value):
        _require(value not in ids.setdefault(kind, set()), f"duplicate {kind} {value}")
        ids[kind].add(value)

    agents = {record["id"] for record in judgement["records"]}
    # A test's severity and editor category, and a detector's skips, are names the catalogue's own lists hold.
    severities = [entry["name"] for entry in data["severities"]]
    editor_categories = [entry["name"] for entry in data["editor_categories"]]
    skips = [entry["name"] for entry in data["skips"]]
    _require(len(set(severities)) == len(severities), "severities lists a name twice")
    _require(len(set(editor_categories)) == len(editor_categories), "editor_categories lists a name twice")
    _require(len(set(skips)) == len(skips), "skips lists a name twice")
    # A source code sits on one scripted check at most, and on one judgement at most: a judgement
    # may share its source code with the scripted check under the same pattern.
    code_checks = {}
    for category in data["categories"]:
        once("category", category["id"])
        once("category slug", slug(category["name"]))
        for pattern in category["patterns"]:
            once("pattern", pattern["id"])
            once("pattern slug", slug(pattern["name"]))
            # The owner, 6 November: a pattern's code is its category's letter and a number.
            _require(re.fullmatch(re.escape(category["id"]) + r"\d+", pattern["id"]) is not None,
                     f"pattern {pattern['id']} {pattern['name']} does not take its category's letter {category['id']}")
            # Decision 3: a pattern's own line exists exactly when it holds more than one test.
            _require((pattern["description"] is None) == (len(pattern["tests"]) == 1),
                     "pattern description must be null exactly when it holds one test: " + pattern["id"])
            names = set()
            for test in pattern["tests"]:
                once("test", test["id"])
                _require(test["severity"] in severities, f"test {test['id']} has a severity the catalogue does not list: {test['severity']}")
                _require(test["editor_category"] is None or test["editor_category"] in editor_categories,
                         f"test {test['id']} has an editor category the catalogue does not list: {test['editor_category']}")
                _require(test["name"] not in names, "test name repeats in its pattern: " + test["id"])
                # A swap record sits on the test that offers it, and a check's tests never store one key twice (PD-390).
                swaps = test["word_swaps"]
                if isinstance(swaps, dict):
                    for key in swaps:
                        once("word_swaps key of " + check_of(test), key)
                # PD-420: each advice line is for one case of the test, so a case is named once.
                cases = [entry["case"] for entry in test["advice"] or []]
                _require(len(set(cases)) == len(cases), "advice names a case twice: " + test["id"])
                names.add(test["name"])
                check = check_of(test)
                _require(placement.get(check, (category, pattern))[1] is pattern, "one check's tests sit in two patterns: " + check)
                placement[check] = (category, pattern)
                if "prompt" in test:
                    _require(check not in question_tests, "two tests hold one agent question: " + test["id"])
                    question_tests[check] = test["id"]
                elif check not in agents or test["id"] in registered_tests:
                    programmatic_ids.add(test["id"])
                if "verdicts" in test:
                    # Which answers flag: findings for a list, the findings member for the composite, and
                    # otherwise some of the test's own choices.
                    verdicts, flagged = test["verdicts"], test["flagged_when"]
                    expected = code_labels.VERDICT_FLAGGED_BY_TYPE.get(verdicts["type"])
                    _require(flagged == expected if expected else isinstance(flagged, list) and set(flagged) <= set(verdicts["values"]),
                             f"test {test['id']}: flagged_when does not fit its {verdicts['type']} verdicts")
                detectors = set()
                for detector in test["detectors"]:
                    for kind in detector["skips"]:
                        _require(kind in skips, f"detector {detector['id']} skips {kind}, which the catalogue's skips do not list")
                    _require(detector["name"] not in detectors, "detector name repeats in its test: " + test["id"])
                    detectors.add(detector["name"])
                for code in test["origin"]["source_patterns"]:
                    _require(codes.get(code, pattern["id"]) == pattern["id"], "source pattern under two patterns: " + code)
                    codes[code] = pattern["id"]
                    kind = "judgement" if check in agents else "scripted"
                    other = code_checks.setdefault((code, kind), check)
                    _require(other == check, f"source pattern {code} sits on two {kind} checks: {other} and {check}")
    _shared_word_swaps({test["id"]: test for _, _, test in tests_of(data)})
    # Part 6 (PD-422): each passage is stored once, so no two tests, and no two roles of one test, show the same one.
    duplicates = duplicate_passages(data)
    _require(not duplicates, "a passage is shown twice: " + "; ".join(
        f"{a[0]} {a[1]} and {b[0]} {b[1]}" for a, b in duplicates))
    if scripted is not None:
        for test_id in scripted:
            _require(test_id in programmatic_ids, "grade.py test has no catalogue record: " + test_id)
        extra = programmatic_ids - registered_tests
        _require(not extra, "catalogue test has no programmatic record or prompt: " + ", ".join(sorted(extra)))
    _require(set(question_tests) <= agents, "catalogue question has no judgement record: "
             + ", ".join(sorted(set(question_tests) - agents)))
    for record in judgement["records"]:
        if record["id"] in OUTSIDE_TESTS:
            _require(record["id"] not in placement, "the rewrite comparison is not a writing test")
            _require("test_id" in record and record["test_id"] is None, "outside judgement has a writing test")
            continue
        _require(record["id"] in placement, "judgement record has no test: " + record["id"])
        _require(record.get("test_id") == question_tests.get(record["id"]) and record["id"] in question_tests,
                 "judgement names the wrong test: " + record["id"])
    return placement


def load(path=PATTERNS_PATH, grade=GRADE_PATH, schema=SCHEMA_PATH, *, resolve_word_swaps=True):
    """The catalogue file, read once by the strict reader and validated (the schema first, then the agent
    questions worked out from it and the identity rules) before anything is projected from it."""
    data = _read(path)
    _require(is_catalogue(data), f"{path} is not the catalogue (expected field_rules and categories)")
    validate(data, schema=_read(schema), scripted=scripted_tests(Path(grade).read_text(encoding="utf-8")))
    return with_same_text(data, resolve_word_swaps=resolve_word_swaps)


# The test fields that make up a block of conditions, in the catalogue's order.
BLOCK_FIELDS = code_labels.BLOCK_FIELDS


def detection_blocks(data, grouping, judgement=None):
    """Detection wording for the app's build: one block per test, keyed by the test's `id`. `grouping` gives
    how a test's lines combine (all, any, sum or None), from the decision that applies them: grade.py's
    condition_grouping."""
    judgement = judgement if judgement is not None else judgement_of(data)
    agents = {r["id"] for r in judgement["records"]}
    data = with_same_text(data)
    return {test["id"]: {"kind": "agent" if check_of(test) in agents else "check",
                         "conditions_needed": grouping(test["id"]),
                         **{field: copy.deepcopy(test[field]) for field in BLOCK_FIELDS}, "skips": []}
            for _, _, test in tests_of(data)}


def check_detection(blocks, data, check, grouping):
    """The one block a check-level reader still shows: its tests' lines in test order, each line once, combined
    by the check's grouping. A check with one test has that test's block."""
    members = [test["id"] for _, _, test in tests_of(data) if check_of(test) == check]
    if members == [check]:
        return blocks[check]
    merged = {"kind": blocks[members[0]]["kind"], "conditions_needed": grouping(check),
              **{field: [] for field in BLOCK_FIELDS}, "skips": []}
    for member in members:
        for field in BLOCK_FIELDS:
            merged[field] += [line for line in blocks[member][field] if line not in merged[field]]
    return merged


def placement_for(data, check_id):
    """New category and pattern identity for one check id; None for the rewrite comparison."""
    if check_id in OUTSIDE_TESTS:
        return None
    for category, pattern, test in tests_of(data):
        if check_of(test) == check_id:
            return {"category": {"letter": category["id"], "slug": slug(category["name"]), "name": category["name"]},
                    "pattern": {"code": pattern["id"], "slug": slug(pattern["name"]), "name": pattern["name"]}}
    raise KeyError(f"Unknown catalogue check id {check_id!r}")


def validated_for_app(raw):
    """The app build's one entry to these checks. `raw` is a file path, or "-" for a request on standard input:
    {"catalogue": <the catalogue as an object>, "judgement": <agent questions or null>}, so an object the app
    supplies meets the same strict read and the same validation as the file. Returns the validated catalogue,
    its agent questions and the schema it was validated against, whose field limits the app's resolved lines
    meet too."""
    schema = _read(SCHEMA_PATH)
    if raw == "-":
        request = read_json(sys.stdin.buffer.read(), "the supplied catalogue")
        _require(isinstance(request, dict) and set(request) == code_labels.SUPPLIED_CATALOGUE_KEYS,
                 "a supplied catalogue comes as {catalogue, judgement}")
        data, judgement = request["catalogue"], request["judgement"]
        _require(is_catalogue(data), "the supplied object is not the catalogue (expected field_rules and categories)")
    else:
        data, judgement = _read(raw), None
        _require(is_catalogue(data), f"{raw} is not the catalogue (expected field_rules and categories)")
    validate(data, judgement, schema=schema, scripted=scripted_tests(GRADE_PATH.read_text(encoding="utf-8")))
    return {"catalogue": with_same_text(data, resolve_word_swaps=False), "judgement": judgement_of(data) if judgement is None else judgement, "schema": schema}


if __name__ == "__main__":
    # The text goes out as ASCII JSON, so each character, a supplementary one included, reaches the app as written.
    try:
        result = validated_for_app(sys.argv[1] if len(sys.argv) > 1 else str(PATTERNS_PATH))
    except ValueError as error:
        sys.stderr.write(str(error) + "\n")
        sys.exit(1)
    sys.stdout.write(json.dumps(result, ensure_ascii=True))
