"""Read ordered word lists using the skill's standard-library JSON and schema reader."""

from copy import deepcopy
from pathlib import Path
import re

from catalogue_tree import _read, json_identity, schema_errors

SOURCE = Path(__file__).with_name("word-lists.json")
SCHEMA = SOURCE.with_suffix(".schema.json")
_TEMPLATE_MARKER = re.compile(r"%\([^)]+\)s")
_CACHE = {}


def read_word_list_entries(path=SOURCE):
    """Return validated records indexed by id, as stored."""
    raw = _read(path)
    errors = schema_errors(raw, _read(SCHEMA))
    if errors:
        raise ValueError(f"{path}: " + "; ".join(errors))
    entries = {entry["id"]: entry for entry in raw["entries"]}
    if len(entries) != len(raw["entries"]):
        raise ValueError(f"{path}: word list ids must be unique")
    names = [entry["name"] for entry in raw["entries"]]
    if len(set(names)) != len(names):
        dups = sorted({name for name in names if names.count(name) > 1})
        raise ValueError(f"{path}: word list names must be unique: {', '.join(dups)}")
    return entries


def _entry_strings(items):
    if isinstance(items, dict):
        return [v for v in items.values() if isinstance(v, str)]
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            out.extend(v for v in item.values() if isinstance(v, str))
    return out


def _validate_no_templates(path, entry):
    for text in _entry_strings(entry["items"]):
        if _TEMPLATE_MARKER.search(text):
            raise ValueError(f"{path}: {entry['id']}: must not contain %(...)s format templates")


def _validate_word_case(path, entry):
    if entry["kind"] != "words":
        return
    seen = set()
    for word in entry["items"]:
        folded = word.casefold()
        if folded in seen:
            raise ValueError(f"{path}: {entry['id']}: repeats word {word!r}")
        seen.add(folded)


def _resolve_entry(path, entries, resolved, entry_id, chain=(), extra_bases=None):
    if entry_id in resolved:
        return resolved[entry_id]
    if entry_id in chain:
        raise ValueError(f"{path}: based_on cycle: " + " -> ".join((*chain, entry_id)))
    if entry_id not in entries:
        if extra_bases and entry_id in extra_bases:
            return extra_bases[entry_id]
        raise ValueError(f"{path}: {chain[-1]}: unknown based_on id {entry_id!r}")
    entry = entries[entry_id]
    relation = entry.get("based_on")
    if relation:
        base = _resolve_entry(path, entries, resolved, relation["id"], (*chain, entry_id), extra_bases)
        if base["kind"] != entry["kind"]:
            raise ValueError(f"{path}: {entry_id}: based_on must have the same kind")
        if not relation.get("add") and not relation.get("remove"):
            raise ValueError(f"{path}: {entry_id}: based_on must add or remove items")
        items = inherited_items(base["items"], relation, f"{path}: {entry_id}")
        if not items:
            raise ValueError(f"{path}: {entry_id}: derived list must stay non-empty")
        entry = {**entry, "items": items}
    _validate_word_case(path, entry)
    _validate_no_templates(path, entry)
    resolved[entry_id] = entry
    return entry


def load_word_lists(path=SOURCE, *, extra_bases=None):
    """Return records indexed by id, resolving based_on within `path` or optional `extra_bases`."""
    resolved_path = Path(path).resolve()
    if extra_bases is not None:
        entries = read_word_list_entries(resolved_path)
        resolved = {}
        return {
            entry_id: _resolve_entry(resolved_path, entries, resolved, entry_id, extra_bases=extra_bases)
            for entry_id in entries
        }
    stat = resolved_path.stat()
    key = (resolved_path, stat.st_mtime_ns, stat.st_size)
    if key not in _CACHE:
        entries = read_word_list_entries(resolved_path)
        resolved = {}
        _CACHE[key] = {entry_id: _resolve_entry(resolved_path, entries, resolved, entry_id) for entry_id in entries}
    return dict(_CACHE[key])


def inherited_items(base, relation, label):
    additions, removals = relation.get("add", []), relation.get("remove", [])
    if isinstance(base, dict):
        current = base.copy()
        removed = [(key, key) for key in removals]
        added = additions
    else:
        current = {json_identity(value): value for value in base}
        removed = [(json_identity(value), value) for value in removals]
        added = [(json_identity(value), value) for value in additions]
    for key, value in removed:
        if key not in current:
            raise ValueError(f"{label}: based_on.remove item {value!r} is absent from the base")
        del current[key]
    for key, value in added:
        if key in current:
            raise ValueError(f"{label}: based_on.add repeats item {value!r}")
        current[key] = value
    return current if isinstance(base, dict) else list(current.values())


def _items(lists, entry_id, *kinds):
    entry = lists[entry_id]
    if entry["kind"] not in kinds:
        raise ValueError(f"{entry_id}: expected {' or '.join(kinds)}, got {entry['kind']}")
    return entry["items"]


def get_list(lists, entry_id):
    return list(_items(lists, entry_id, "words", "phrases"))


def get_set(lists, entry_id):
    return set(get_list(lists, entry_id))


def get_map(lists, entry_id):
    return dict(_items(lists, entry_id, "map"))


def get_rows(lists, entry_id):
    return deepcopy(_items(lists, entry_id, "rows"))


def get_alternatives(lists, entry_id):
    return list(_items(lists, entry_id, "pattern_alternatives"))
