"""Build an Anki deck (.apkg) from a folder of card files.

Usage:
    uv run --with genanki python build.py [--check] examples/joe-hudson

With --check, validates deck.json and all cards without writing a .apkg.

The folder holds:
    deck.json     deck name, output file name, note type ids, subdecks
    cards/*.json  card files (format in docs/card-format.md)

Each note's id comes from its own text, so importing a rebuilt file
updates the notes you already have instead of adding copies.

The build checks deck.json and every card before it writes anything.
If deck.json or a card is malformed, or two cards have the same
question, it prints one line per problem as "file: reason" or
"file[index]: reason" and stops with exit code 1. The old .apkg is then
left as it was.
"""

import hashlib
import html
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import genanki

CSS = """
.card { font-family: -apple-system, system-ui, sans-serif; font-size: 20px;
        line-height: 1.45; text-align: left; max-width: 36em; margin: 0 auto;
        padding: 0 16px; color: #1d1d1f; background: #fbfaf7; }
.nightMode .card, .night_mode .card { color: #ece9e2; background: #1c1b19; }
.context { font-size: 14px; letter-spacing: .02em; text-transform: uppercase;
           color: #8a8478; margin-bottom: .6em; }
.kind { font-size: 13px; color: #a0522d; margin-left: .5em; text-transform: none; }
.extra { margin-top: 1em; font-size: 17px; color: #55514a; }
.nightMode .extra, .night_mode .extra { color: #b9b4aa; }
.source { margin-top: 1.2em; font-size: 14px; }
.source a { color: #8a6d3b; }
.cloze { font-weight: 600; color: #a0522d; }
hr#answer { border: 0; border-top: 1px solid #d8d3c8; margin: 1em 0; }
"""

HEAD = '<div class="context">{{Context}}{{#Kind}}<span class="kind">{{Kind}}</span>{{/Kind}}</div>'
TAIL = (
    '{{#Extra}}<div class="extra">{{Extra}}</div>{{/Extra}}'
    '{{#Source}}<div class="source">{{Source}}</div>{{/Source}}'
)

# Each card type and the fields it uses. The first field is the question:
# it gives the note its id, unless the card has a "key".
TYPES = {"basic": ("front", "back"), "cloze": ("text",)}
# The fields of the other card types, which a card must leave empty.
UNUSED = {
    t: tuple(f for other in TYPES if other != t for f in TYPES[other]) for t in TYPES
}

# Default kinds and the labels they show on the card. "idea" shows no label.
# The "kind_labels" map in deck.json can override these or declare new kinds.
KIND_LABEL = {
    "idea": "",
    "practice": "try it",
    "story": "story",
    "safety": "safety",
    "evidence": "evidence",
}
CLOZE_RE = re.compile(r"\{\{c[1-9]\d*::.+?\}\}", re.DOTALL)

# Optional keys of deck.json. Only "name" is required.
DECK_IDS = ("basic_model_id", "cloze_model_id")
DECK_TEXT = (
    "output",
    "section_url",
    "section_label",
    "section_tag",
    "source_tag",
    "default_subdeck",
)

# The fields a card may have. Any other field is a spelling mistake.
CARD_FIELDS = {
    "type",
    "context",
    "front",
    "back",
    "text",
    "extra",
    "kind",
    "priority",
    "section",
    "source_title",
    "source_url",
    "tags",
    "key",
}


def model_ids(cfg):
    name = cfg["name"]
    basic_id = cfg.get("basic_model_id")
    if basic_id is None:
        basic_id = deck_id(f"{name} Basic")
    cloze_id = cfg.get("cloze_model_id")
    if cloze_id is None:
        cloze_id = deck_id(f"{name} Cloze")
    return basic_id, cloze_id


def models(cfg):
    name = cfg["name"]
    basic_id, cloze_id = model_ids(cfg)
    basic = genanki.Model(
        basic_id,
        f"{name} Basic",
        css=CSS,
        fields=[
            {"name": n} for n in ["Context", "Front", "Back", "Extra", "Source", "Kind"]
        ],
        templates=[
            {
                "name": "Card 1",
                "qfmt": HEAD + "{{Front}}",
                "afmt": "{{FrontSide}}<hr id=answer>{{Back}}" + TAIL,
            }
        ],
    )
    cloze = genanki.Model(
        cloze_id,
        f"{name} Cloze",
        css=CSS,
        model_type=genanki.Model.CLOZE,
        fields=[{"name": n} for n in ["Context", "Text", "Extra", "Source", "Kind"]],
        templates=[
            {
                "name": "Cloze",
                "qfmt": HEAD + "{{cloze:Text}}",
                "afmt": HEAD + "{{cloze:Text}}" + TAIL,
            }
        ],
    )
    return basic, cloze


def deck_id(name):
    return int(hashlib.sha1(name.encode()).hexdigest()[:8], 16) | (1 << 30)


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def source(c, cfg):
    """Return the card's source link (HTML) and its source tag.

    The link points to the essay section if the card has a "section",
    else to "source_url", else there is no link. The tag says whether the
    card comes from the section page (a "section", or a "source_url" equal
    to "section_url") or from another source.
    """
    section_url = (cfg.get("section_url") or "").strip()
    if c.get("section") and section_url:
        label = c["section"].replace("-", " ").capitalize()
        prefix = (cfg.get("section_label") or "").strip() or "Source"
        href = html.escape(f"{section_url}#{c['section']}")
        link = f'<a href="{href}">{html.escape(prefix)}: {html.escape(label)}</a>'
    elif c.get("source_url"):
        title = html.escape(c.get("source_title") or "Source")
        link = f'<a href="{html.escape(c["source_url"])}">{title}</a>'
    else:
        link = ""
    from_section = c.get("section") or (
        section_url and c.get("source_url") == section_url
    )
    tag = (
        (cfg.get("section_tag") or "").strip() or "from::section"
        if from_section
        else (cfg.get("source_tag") or "").strip() or "from::source"
    )
    return link, tag


def deck_problems(cfg):
    """Return the reasons deck.json cannot be used (empty if it is fine)."""
    if not isinstance(cfg, dict):
        return ["must hold a JSON object"]
    out = []
    unknown = sorted(
        set(cfg) - {"name", "subdecks", "kind_labels", *DECK_IDS, *DECK_TEXT}
    )
    if unknown:
        out.append(
            f"unknown key(s) {unknown}; check the spelling in docs/card-format.md"
        )
    if not isinstance(cfg.get("name"), str) or not cfg["name"].strip():
        out.append("needs a non-empty 'name'")
    for key in DECK_IDS:
        v = cfg.get(key)
        if v is not None and (type(v) is not int or not 0 < v < 2**63):
            out.append(f"{key} is {v!r}; it must be a whole number above 0")
    if (
        isinstance(cfg.get("name"), str)
        and cfg["name"].strip()
        and all(
            cfg.get(k) is None or (type(cfg.get(k)) is int and 0 < cfg[k] < 2**63)
            for k in DECK_IDS
        )
    ):
        basic_id, cloze_id = model_ids(cfg)
        if basic_id == cloze_id:
            out.append("basic_model_id and cloze_model_id must be different")
    for key in DECK_TEXT:
        v = cfg.get(key)
        if v is not None and not isinstance(v, str):
            out.append(f"{key} must be text")
    for key in ("section_tag", "source_tag"):
        v = cfg.get(key)
        if isinstance(v, str) and any(ch.isspace() for ch in v.strip()):
            out.append(f"{key} is {v!r}; Anki tags cannot contain spaces")
    output = cfg.get("output")
    if (
        isinstance(output, str)
        and output.strip()
        and ("/" in output or "\\" in output or not output.endswith(".apkg"))
    ):
        out.append(f"output is {output!r}; it must be a file name that ends in .apkg")
    subdecks = cfg.get("subdecks", {})
    if not isinstance(subdecks, dict) or not all(
        isinstance(v, str) and v.strip() for v in subdecks.values()
    ):
        out.append("subdecks must map card file names to non-empty subdeck names")
    labels = cfg.get("kind_labels", {})
    if not isinstance(labels, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str)
        for k, v in labels.items()
    ):
        out.append("kind_labels must map non-empty kind names to label text")
    elif any(any(ch.isspace() for ch in k) for k in labels):
        spaced = sorted(k for k in labels if any(ch.isspace() for ch in k))
        out.append(
            f"kind_labels key(s) {spaced} contain spaces; Anki tags cannot contain spaces"
        )
    return out


def problems(c, cfg, allowed_kinds=None):
    """Return the reasons the card cannot be built (empty if it is fine).

    main() has already filled in the default kind and priority.
    """
    if allowed_kinds is None:
        allowed_kinds = {**KIND_LABEL, **cfg.get("kind_labels", {})}
    if not isinstance(c, dict):
        return ["a card must be a JSON object"]
    card_type = c.get("type")
    if card_type not in TYPES:
        return [f"type is {card_type!r}; it must be one of {sorted(TYPES)}"]
    out = []
    unknown = sorted(set(c) - CARD_FIELDS)
    if unknown:
        out.append(
            f"unknown field(s) {unknown}; check the spelling in docs/card-format.md"
        )
    for f in TYPES[card_type]:
        if not isinstance(c.get(f), str) or not c[f].strip():
            out.append(f"a {card_type} card needs a non-empty {f!r}")
    for f in UNUSED[card_type]:
        if c.get(f):
            out.append(f"a {card_type} card must leave {f!r} empty")
    text = c.get("text")
    if (
        card_type == "cloze"
        and isinstance(text, str)
        and text.strip()
        and not CLOZE_RE.search(text)
    ):
        out.append("a cloze card's text needs {{c1::...}}")
    if c["kind"] not in allowed_kinds:
        out.append(f"kind is {c['kind']!r}; it must be one of {list(allowed_kinds)}")
    p = c["priority"]
    if type(p) is not int or p < 1:
        out.append(f"priority is {p!r}; it must be a positive integer")
    for f in ("context", "extra", "section", "source_title", "source_url"):
        if f in c and c[f] is not None and not isinstance(c[f], str):
            out.append(f"{f} must be text")
    tags = c.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        out.append("tags must be a list of text")
    key = c.get("key", "")
    if not isinstance(key, str) or (key and not key.strip()):
        out.append("key must be text: the old question, or empty")
    if (
        isinstance(c.get("section"), str)
        and c["section"]
        and not (cfg.get("section_url") or "").strip()
    ):
        out.append("the card has a section, but deck.json has no section_url")
    return out


def identity(c):
    """The text that gives the note its id: "key", else the question."""
    return (c.get("key") or c[TYPES[c["type"]][0]]).strip().lower()


def _load_deck_config(deck_file):
    try:
        cfg = json.loads(deck_file.read_text())
    except FileNotFoundError:
        sys.exit(f"{deck_file}: not found. No deck was written.")
    except json.JSONDecodeError as e:
        sys.exit(f"{deck_file}: not valid JSON: {e}. No deck was written.")
    bad = deck_problems(cfg)
    if bad:
        print("\n".join(f"{deck_file}: {reason}" for reason in bad), file=sys.stderr)
        sys.exit(f"{len(bad)} problem(s) in deck.json. No deck was written.")
    return cfg


@dataclass(frozen=True)
class _ValidationSpec:
    cfg: dict[str, Any]
    kind_label: dict[str, str]
    first: dict[str, str] = field(default_factory=dict)
    cards: list[tuple[int, str, int, str, dict[str, Any]]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _validate_card_file(path: Path, deck: str, spec: _ValidationSpec) -> None:
    try:
        content = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        spec.errors.append(f"{path}: not valid JSON: {e}")
        return
    if not isinstance(content, list):
        spec.errors.append(f"{path}: the file must hold a JSON array of cards")
        return
    for i, raw in enumerate(content):
        where = f"{path}[{i}]"
        if not isinstance(raw, dict):
            spec.errors.extend(
                f"{where}: {reason}"
                for reason in problems(raw, spec.cfg, spec.kind_label)
            )
            continue
        card: dict[str, Any] = {"kind": "idea", "priority": 2, **raw}
        bad = problems(card, spec.cfg, spec.kind_label)
        if bad:
            spec.errors.extend(f"{where}: {reason}" for reason in bad)
            continue
        key = identity(card)
        if key in spec.first:
            spec.errors.append(
                f"{where}: same question (or key) as {spec.first[key]}; "
                "reword one of them or delete one"
            )
            continue
        spec.first[key] = where
        spec.cards.append((card["priority"], path.stem, i, deck, card))


def _collect_cards(folder, deck_file, cfg, kind_label):
    card_files = sorted((folder / "cards").glob("*.json"))
    if not card_files:
        sys.exit(
            f"{folder / 'cards'}: no card files (*.json) found. No deck was written."
        )
    root = cfg["name"]
    subdecks = cfg.get("subdecks", {})
    default_subdeck = cfg.get("default_subdeck") or ""
    stems = {p.stem for p in card_files}
    errors = [
        f"{deck_file}: subdecks key {k!r} does not match any file in cards/"
        for k in sorted(set(subdecks) - stems)
    ]
    spec = _ValidationSpec(cfg=cfg, kind_label=kind_label, errors=errors)
    for path in card_files:
        sub = subdecks.get(path.stem, default_subdeck)
        deck = f"{root}::{sub}" if sub else root
        _validate_card_file(path, deck, spec)
    if spec.errors:
        print("\n".join(spec.errors), file=sys.stderr)
        sys.exit(
            f"{len(spec.errors)} problem(s) in the card files. No deck was written."
        )
    return spec.cards


def _build_decks(cards, cfg, kind_label):
    basic, cloze = models(cfg)
    root = cfg["name"]
    decks = {}
    # Each new card gets its own queue position (due), priority 1 first.
    # Without it every new card has position 0 and the order is lost.
    for due, (*_, deck, card) in enumerate(sorted(cards, key=lambda x: x[:3]), start=1):
        tags = [s for t in card.get("tags", []) if (s := slug(t))]
        tags += [f"kind::{card['kind']}", f"priority::{card['priority']}"]
        link, source_tag = source(card, cfg)
        tags.append(source_tag)
        kind = html.escape(kind_label[card["kind"]])
        guid = genanki.guid_for(root, identity(card))
        if card["type"] == "basic":
            model = basic
            fields = [
                card.get("context") or "",
                card["front"],
                card["back"],
                card.get("extra") or "",
                link,
                kind,
            ]
        else:
            model = cloze
            fields = [
                card.get("context") or "",
                card["text"],
                card.get("extra") or "",
                link,
                kind,
            ]
        note = genanki.Note(model=model, fields=fields, tags=tags, guid=guid, due=due)
        decks.setdefault(deck, genanki.Deck(deck_id(deck), deck)).add_note(note)
    return decks


def _write_package(decks, out):
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out.name}.", suffix=".tmp", dir=out.parent
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        genanki.Package(list(decks.values())).write_to_file(tmp)
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def main(folder, check_only=False):
    folder = Path(folder)
    deck_file = folder / "deck.json"
    cfg = _load_deck_config(deck_file)
    kind_label = {**KIND_LABEL, **cfg.get("kind_labels", {})}

    # Check every card before writing anything so a broken deck never overwrites an existing .apkg.
    cards = _collect_cards(folder, deck_file, cfg, kind_label)
    if check_only:
        print(f"{len(cards):5d}  cards OK in {folder}")
        return

    decks = _build_decks(cards, cfg, kind_label)
    out = folder / ((cfg.get("output") or "").strip() or "deck.apkg")
    _write_package(decks, out)
    for name, d in sorted(decks.items()):
        print(f"{len(d.notes):5d}  {name}")
    print(f"{sum(len(d.notes) for d in decks.values()):5d}  notes in {out}")


if __name__ == "__main__":
    args = sys.argv[1:]
    check_only = "--check" in args
    args = [a for a in args if a != "--check"]
    if len(args) != 1:
        sys.exit(__doc__)
    main(args[0], check_only=check_only)
