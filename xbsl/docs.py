"""Runtime access to the Element documentation (docs.sqlite): search, page, tree, symbol.

The database is built by `tools/extract_docs.py` from the distribution and lives in the
data bundle at `<root>/<version>/docs.sqlite` next to `stdlib.json` (see dataset.py). The
documentation is optional: when the database is missing, `available()` returns False and
the other functions return an empty result, so the MCP server and the LSP keep working
without it.

A connection is opened per request and closed right away: requests are rare (driven by a
user action), while the database file is not kept open - it can be rebuilt while the
server is alive (on Windows an open connection blocks overwriting).

Built on top of this API: the MCP tools (Claude searches methods, their properties and
parameters), the LSP "docs for the symbol under the cursor" endpoint, and the extension
panel (tree + HTML view).
"""
from __future__ import annotations

import os
import re
import sqlite3
from functools import lru_cache
from html import unescape
from pathlib import Path
from typing import NamedTuple

from xbsl import dataset, i18n, terms

MESSAGES = {
    "docs.section-not-found": {
        "ru": "Раздела '{section}' на странице нет.",
        "en": "The page has no section '{section}'.",
    },
    "docs.member-of-many": {
        "ru": "'{member}' объявлен у нескольких типов ({count}); спросите"
              " '{owner}.{member}' или посмотрите type_members {owner}.",
        "en": "'{member}' is declared by several types ({count}); ask for"
              " '{owner}.{member}' or look at type_members {owner}.",
    },
    "docs.unknown-corpus": {
        "ru": "Неизвестный раздел документации '{corpus}'. Допустимы: element, script, all.",
        "en": "Unknown documentation corpus '{corpus}'. Valid values: element, script, all.",
    },
}
i18n.register(MESSAGES)

_DB_NAME = "docs.sqlite"
#: Documentation corpora: platform 1C:Element (versioned), standalone 1C:Element.Script, or both.
CORPUS_ELEMENT = "element"
CORPUS_SCRIPT = "script"
CORPUS_ALL = "all"
CORPORA = (CORPUS_ELEMENT, CORPUS_SCRIPT, CORPUS_ALL)
#: Page id prefix that unambiguously addresses the 1C:Element.Script corpus without colliding with 1C:Element.
SCRIPT_ID_PREFIX = "script:"
_ENV_SCRIPT_DOCS_DIR = "XBSL_SCRIPT_DOCS_DIR"
_script_root_override: Path | None = None
# Plain-text extraction for a short page summary (the metadata-tree category tooltip).
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
# A section boundary of a cleaned page: an h2 heading, or an h1 after the page's own (the
# index pages open a second h1 for their type list); h3/h4 stay inside their section.
_SECTION_RE = re.compile(r"<h([12])\b[^>]*>(.*?)</h\1>", re.S)
# The head of a page - what stands before the first section - answers to this name.
HEAD_TITLE = "Описание"
# The head of a reference page opens with the qualified name and the availability, both in code.
_CODE_PREAMBLE_RE = re.compile(r"^\s*<p>(?:\s*<code>[^<]*</code>\s*)+</p>")
# The same preamble as text, for a page cleaned without the code markup: an optional qualified
# name (one token) and the availability line, anchored to the start so that prose that happens
# to mention availability later is left alone.
_TEXT_PREAMBLE_RE = re.compile(r"^(?:\S+\s+)?Доступность:\s*\S+\s+")
# A paragraph that is nothing but a bold caption opens the blocks after the description
# (the comparison, the literals, the key and the hash) - facts, not prose.
_BOLD_CAPTION_RE = re.compile(r"<p>\s*<strong>[^<]*</strong>\s*</p>")
# A topic keeps its description under this heading rather than in the head.
_TOPIC_DESCRIPTION = "Общее описание"
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")
# English names of the standard sections of a reference page. The pages carry Russian headings
# only, so an English request is matched through this table - a translation of the fixed set
# of headings the reference uses, not a platform dictionary; the Russian spelling is compared
# case-insensitively as it is.
SECTION_ALIASES = {
    "description": HEAD_TITLE,
    "type hierarchy": "Иерархия типа",
    "hierarchy": "Иерархия типа",
    "inheritance hierarchy": "Иерархия наследования",
    "constructors": "Конструкторы",
    "properties": "Свойства",
    "methods": "Методы",
    "events": "События",
    "elements": "Элементы",
    "fields": "Поля",
    "literals": "Литералы",
    "parameters": "Параметры",
    "syntax": "Синтаксис",
    "examples": "Примеры",
    "example": "Пример",
    "see also": "См. также",
    "inherited methods": "Список унаследованных методов",
    "inherited properties": "Список унаследованных свойств",
    "inherited events": "Список унаследованных событий",
}
#: The sections whose h3 headings are the type's OWN members. The inherited lists are left
#: out on purpose - their h3 name the ANCESTOR, not a member, and a member is documented where
#: it is declared; so are the constructors, whose heading repeats the name of the type itself.
MEMBER_SECTIONS = frozenset({
    "Свойства", "Методы", "События", "Элементы", "Поля", "Динамические свойства",
})
# A component's generated members live in guide topics, below the type syntax rather than in a
# reference-page member section. Other topic headings are prose structure, not symbol entries.
_TOPIC_MEMBER_SECTION_RE = re.compile(r"^Тип\s*<[^>]+>$")
# Any heading down to h3: the member index and the member block both walk the same boundaries
# (h1/h2 open a section, h3 opens a member), while h4 stays inside its member.
_HEADING_RE = re.compile(r"<h([123])\b[^>]*>(.*?)</h\1>", re.S)
#: The property references (the root page of each section): the keys a yaml description of a
#: project element, an interface component or an integration process schema writes. Their
#: titles repeat the names of the language types and members (`Button`, `Catalog`, the `Date`
#: of a document, the `Code` of a catalog), while a symbol names a type or a member - so such a
#: page never answers a symbol; search, the tree and the page id reach it.
PROPERTY_REFERENCES = (
    "stdlib/element/ProjectElements",
    "stdlib/element/InterfaceComponents",
    "stdlib/element/IntegrationProcessSchema",
)
#: The glossary: a page per term of the documentation. Its titles are ordinary words of the
#: platform (the Russian for "value", "task", "expression"), and a symbol spelled that way is a
#: variable, a type or a member rather than the term - so a glossary page never answers a symbol
#: either.
GLOSSARY = "topics/terms"
#: The roots of the pages that never answer a symbol: a root page and every page under it.
_NOT_SYMBOL_ROOTS = (*PROPERTY_REFERENCES, GLOSSARY)
_IN_NOT_SYMBOL_ROOTS = (
    "(" + " OR ".join(["id = ? OR id LIKE ?"] * len(_NOT_SYMBOL_ROOTS)) + ")"
)
_NOT_SYMBOL_PATTERNS = tuple(
    value for root in _NOT_SYMBOL_ROOTS for value in (root, root + "/%")
)
# Query token: letters (incl. Cyrillic), digits, underscore - everything else is dropped for FTS5.
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
# Images live as files next to the database (`<version>/assets/...`), mime is derived from the extension.
_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp",
}


class _MemberPlace(NamedTuple):
    """A documentation heading that defines a member, and the section that contains it."""

    title: str
    page_id: str
    section: str
    member: str


def set_script_docs_root(path: str | os.PathLike[str] | None) -> None:
    """Pin the 1C:Element.Script documentation directory for this process (None restores default)."""
    global _script_root_override
    _script_root_override = Path(path) if path is not None else None


def script_docs_root() -> Path:
    """Directory holding the standalone 1C:Element.Script docs.sqlite and its assets.

    Resolution order: explicit set_script_docs_root() > env XBSL_SCRIPT_DOCS_DIR >
    sibling `script/` next to the active 1C:Element data root (`<data_root>/../script`).
    """
    if _script_root_override is not None:
        return _script_root_override
    env = os.environ.get(_ENV_SCRIPT_DOCS_DIR)
    if env:
        return Path(env)
    return dataset.data_root().parent / CORPUS_SCRIPT


def _normalize_corpus(corpus: str | None) -> str:
    if corpus is None or not str(corpus).strip():
        return CORPUS_ELEMENT
    value = str(corpus).strip().lower()
    if value not in CORPORA:
        raise ValueError(i18n.t("docs.unknown-corpus", corpus=corpus))
    return value


def _split_doc_id(doc_id: str, corpus: str | None = None) -> tuple[str, str]:
    """Resolve (corpus, raw_id) from a possibly `script:`-prefixed page identifier."""
    if doc_id.startswith(SCRIPT_ID_PREFIX):
        return CORPUS_SCRIPT, doc_id[len(SCRIPT_ID_PREFIX):]
    return _normalize_corpus(corpus), doc_id


def available(version: str | None = None, corpus: str = CORPUS_ELEMENT) -> bool:
    """Whether a documentation database exists for the selected corpus and version."""
    selected = _normalize_corpus(corpus)
    if selected == CORPUS_ELEMENT:
        return dataset.has_data_file(_DB_NAME, version)
    if selected == CORPUS_SCRIPT:
        return (script_docs_root() / _DB_NAME).is_file()
    return available(version, CORPUS_ELEMENT) or available(version, CORPUS_SCRIPT)


def corpora(version: str | None = None) -> list[str]:
    """Available documentation corpora in priority order."""
    return [name for name in (CORPUS_ELEMENT, CORPUS_SCRIPT) if available(version, name)]


def _open(version: str | None = None) -> sqlite3.Connection | None:
    """A fresh read-only connection (the caller must close it) or None if there is no database."""
    if not available(version, CORPUS_ELEMENT):
        return None
    from xbsl import data_storage
    return data_storage.open_docs(dataset.data_root(), dataset.resolve_version(version))


def _open_script() -> sqlite3.Connection | None:
    """A fresh read-only connection to the 1C:Element.Script docs.sqlite, or None if absent."""
    path = script_docs_root() / _DB_NAME
    if not path.is_file():
        return None
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _fts_terms(query: str) -> list[str]:
    """Free text -> safe FTS5 terms: quoted words, the last one a prefix (convenient while typing)."""
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return []
    return [f'"{t}"' for t in tokens[:-1]] + [f'"{tokens[-1]}"*']


def _fts_query(query: str) -> str:
    """The strict expression: every word must be on the page (FTS5 joins by AND implicitly)."""
    return " ".join(_fts_terms(query))


def _match(con: sqlite3.Connection, expr: str, limit: int) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT p.id, p.title, p.qualified, p.kind, p.availability, p.url,"
        "       snippet(pages_fts, 3, '', '', ' ... ', 12) AS snippet "
        "FROM pages_fts f JOIN pages p ON p.id = f.id "
        "WHERE pages_fts MATCH ? ORDER BY bm25(pages_fts) LIMIT ?",
        (expr, limit),
    ).fetchall()


def _match_scored(con: sqlite3.Connection, expr: str, limit: int) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT p.id, p.title, p.qualified, p.kind, p.availability, p.url,"
        "       snippet(pages_fts, 3, '', '', ' ... ', 12) AS snippet,"
        "       bm25(pages_fts) AS _rank "
        "FROM pages_fts f JOIN pages p ON p.id = f.id "
        "WHERE pages_fts MATCH ? ORDER BY bm25(pages_fts) LIMIT ?",
        (expr, limit),
    ).fetchall()


def _by_coverage(con: sqlite3.Connection, terms: list[str], limit: int) -> list[dict]:
    """An OR search ranked by how many of the query words a page carries, bm25 breaking ties.

    Plain bm25 over an OR expression answers with pages that repeat ONE of the words, and buries
    the page that carries several: measured on the shipped documentation, for "ПередЗакрытием
    закрытие формы вопрос" the page named after two of the words stood 17th, below pages matching
    "закрытие" alone. Coverage first is what a multi-word query means.

    Coverage is counted by an id-only lookup per word, so no page text is read for it.
    """
    candidates = _match(con, " OR ".join(terms), max(limit * 5, 50))
    if not candidates:
        return []
    coverage = dict.fromkeys((row["id"] for row in candidates), 0)
    for term in terms:
        for row in con.execute("SELECT id FROM pages_fts WHERE pages_fts MATCH ?", (term,)):
            if row["id"] in coverage:
                coverage[row["id"]] += 1
    # The candidate order is bm25 already, so an index tiebreaker keeps it inside a coverage group.
    ranked = sorted(enumerate(candidates), key=lambda pair: (-coverage[pair[1]["id"]], pair[0]))
    return [dict(row) for _, row in ranked[:limit]]


def _search_corpus_scored(
    con: sqlite3.Connection,
    terms: list[str],
    limit: int,
    corpus_name: str,
    *,
    tag_corpus: bool,
) -> list[tuple[int, int, float, dict]]:
    """Search one connection and return (relaxed, -coverage, bm25, hit) tuples for merging."""
    def format_hit(row: sqlite3.Row) -> dict:
        item = {key: row[key] for key in row.keys() if key != "_rank"}
        if corpus_name == CORPUS_SCRIPT:
            item["id"] = SCRIPT_ID_PREFIX + item["id"]
        if tag_corpus:
            item["corpus"] = corpus_name
        return item

    strict = _match_scored(con, " ".join(terms), limit)
    if strict or len(terms) == 1:
        return [(0, -len(terms), float(r["_rank"]), format_hit(r)) for r in strict]
    candidates = _match_scored(con, " OR ".join(terms), max(limit * 5, 50))
    if not candidates:
        return []
    coverage = dict.fromkeys((row["id"] for row in candidates), 0)
    for term in terms:
        for row in con.execute("SELECT id FROM pages_fts WHERE pages_fts MATCH ?", (term,)):
            if row["id"] in coverage:
                coverage[row["id"]] += 1
    ranked = sorted(enumerate(candidates), key=lambda pair: (-coverage[pair[1]["id"]], pair[0]))
    return [
        (1, -coverage[row["id"]], float(row["_rank"]), format_hit(row))
        for _, row in ranked[:limit]
    ]


def search(
    query: str,
    limit: int = 10,
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> list[dict]:
    """Full-text search over the documentation, bm25 ranking (best first).

    Words are required together first; when nothing carries them all, the search relaxes to
    "any of them" ranked by coverage instead of answering nothing (see `_by_coverage`).
    `corpus` chooses `"element"` (1C:Element, default), `"script"` (1C:Element.Script), or
    `"all"` (both corpora merged with each hit tagged by `"corpus"`).
    """
    selected = _normalize_corpus(corpus)
    terms = _fts_terms(query)
    if not terms:
        return []
    if selected == CORPUS_ELEMENT:
        con = _open(version)
        if con is None:
            return []
        try:
            rows = _match(con, " ".join(terms), limit)
            if rows or len(terms) == 1:
                return [dict(r) for r in rows]
            return _by_coverage(con, terms, limit)
        finally:
            con.close()
    if selected == CORPUS_SCRIPT:
        con = _open_script()
        if con is None:
            return []
        try:
            scored = _search_corpus_scored(con, terms, limit, CORPUS_SCRIPT, tag_corpus=True)
            return [item for _, _, _, item in scored]
        finally:
            con.close()
    combined: list[tuple[int, int, float, int, dict]] = []
    for order, (name, opener) in enumerate(((CORPUS_ELEMENT, lambda: _open(version)),
                                            (CORPUS_SCRIPT, _open_script))):
        con = opener()
        if con is None:
            continue
        try:
            for relaxed, neg_cov, rank, item in _search_corpus_scored(
                con, terms, limit, name, tag_corpus=True
            ):
                combined.append((relaxed, neg_cov, rank, order, item))
        finally:
            con.close()
    combined.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3]))
    return [entry[4] for entry in combined[:limit]]


def _read_page(con: sqlite3.Connection | None, raw_id: str, corpus_name: str) -> dict | None:
    if con is None:
        return None
    try:
        row = con.execute(
            "SELECT id, kind, title, qualified, availability, url, html FROM pages WHERE id = ?",
            (raw_id,),
        ).fetchone()
        if not row:
            return None
        rec = dict(row)
        if corpus_name == CORPUS_SCRIPT:
            rec["id"] = SCRIPT_ID_PREFIX + rec["id"]
            rec["corpus"] = CORPUS_SCRIPT
        return rec
    finally:
        con.close()


def page(doc_id: str, version: str | None = None, corpus: str | None = None) -> dict | None:
    """Full page record (with cleaned HTML) by its id, or None.

    A `script:`-prefixed id always reads from the 1C:Element.Script corpus; an unprefixed id
    reads from `corpus` (`"element"` by default, `"script"`, or `"all"`).
    """
    if not doc_id:
        return None
    selected, raw_id = _split_doc_id(doc_id, corpus)
    if selected == CORPUS_ELEMENT:
        return _read_page(_open(version), raw_id, CORPUS_ELEMENT)
    if selected == CORPUS_SCRIPT:
        return _read_page(_open_script(), raw_id, CORPUS_SCRIPT)
    return (
        _read_page(_open(version), raw_id, CORPUS_ELEMENT)
        or _read_page(_open_script(), raw_id, CORPUS_SCRIPT)
    )


def type_pages(version: str | None = None) -> list[dict]:
    """All reference pages of kind 'type' (id, title, qualified, html), ordered by id.

    A bulk read for offline consumers - tools/extract_uischema.py derives the interface
    component ui schema from these pages. Empty list when the documentation is absent.
    """
    con = _open(version)
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT id, title, qualified, html FROM pages WHERE kind = 'type' ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def guide_pages(version: str | None = None) -> list[dict]:
    """All pages that are NOT type reference articles (id, title, html), ordered by id.

    The guides carry what the reference does not: the yaml keys of a component instance are
    listed by the per-component guide topics, and some of them (the auto-interface flag, a
    property the reference page simply omits) appear nowhere else. A bulk read for offline
    consumers - xbsl/extract/uischema.py folds those names into the ui schema. Empty list
    when the documentation is absent.
    """
    con = _open(version)
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT id, title, html FROM pages WHERE kind <> 'type' ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _read_tree(con: sqlite3.Connection | None, *, prefix_pages: bool = False) -> list[dict]:
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT node, parent, ord, label, page, anchor, kind FROM tree "
            "ORDER BY parent IS NOT NULL, parent, ord"
        ).fetchall()
        out = [dict(r) for r in rows]
        if prefix_pages:
            for item in out:
                if item.get("page"):
                    item["page"] = SCRIPT_ID_PREFIX + item["page"]
        return out
    except sqlite3.OperationalError:
        return []  # old-schema database (no curated tree) - empty result rather than a failure
    finally:
        con.close()


def tree(version: str | None = None, corpus: str = CORPUS_ELEMENT) -> list[dict]:
    """Flat list of curated table-of-contents nodes - the consumer builds the tree.

    Node: node (node id), parent (parent id, or None for a tab section), label (caption),
    page (page id to link to, otherwise None), anchor (section id on the page for a heading
    node), kind (section/category/link/heading).
    """
    selected = _normalize_corpus(corpus)
    if selected == CORPUS_ELEMENT:
        return _read_tree(_open(version))
    if selected == CORPUS_SCRIPT:
        return _read_tree(_open_script(), prefix_pages=True)
    nodes = _read_tree(_open(version))
    script_nodes = _read_tree(_open_script(), prefix_pages=True)
    if not script_nodes:
        return nodes
    offset = max((n["node"] for n in nodes), default=0)
    root_ord = sum(1 for n in nodes if n["parent"] is None)
    for item in script_nodes:
        shifted = dict(item)
        shifted["node"] = item["node"] + offset
        if item["parent"] is not None:
            shifted["parent"] = item["parent"] + offset
        else:
            shifted["ord"] = item["ord"] + root_ord
        nodes.append(shifted)
    return nodes


def _for_symbol_in(con: sqlite3.Connection | None, name: str, *, prefix: str = "") -> str | None:
    if con is None:
        return None
    try:
        found = _page_of(con, name)
        if found is not None:
            return prefix + found
        russian = terms.russian(name, "types") or terms.common_russian(name)
        if russian and russian != name:
            found = _page_of(con, russian)
            return (prefix + found) if found is not None else None
        return None
    finally:
        con.close()


def for_symbol(
    name: str,
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> str | None:
    """Page id for a symbol/type name on a CONFIDENT match, otherwise None.

    A match is an exact title or the last qualifier segment (`Стд::...::Массив`); for a
    type we prefer the reference (stdlib) page over a guide topic with the same title.
    There is NO fuzzy (full-text) fallback here: a method section (e.g. `Настроить`) has
    no exact page, and a guide topic guessed by the word is confusing - candidates are
    picked by the caller via search().

    A property reference (PROPERTY_REFERENCES) and a glossary term (GLOSSARY) never answer: a
    name their titles repeat is a type's or a member's, and the callers look a member up when
    this answers nothing.

    The qualifier match is REFERENCE pages only: a topic's `qualified` is whatever `Std::...`
    its text happened to mention first (the topic about breakpoints quotes `Std::Array::Add`),
    so matching topics that way documents a name with an unrelated article.

    The pages are Russian, the platform is bilingual: a name that finds nothing is tried once
    more under its Russian spelling, so `Array` answers with the page of the type it names
    instead of with nothing at all.
    """
    selected = _normalize_corpus(corpus)
    if not name:
        return None
    name = name.strip()
    if selected == CORPUS_ELEMENT:
        return _for_symbol_in(_open(version), name)
    if selected == CORPUS_SCRIPT:
        return _for_symbol_in(_open_script(), name, prefix=SCRIPT_ID_PREFIX)
    return (
        _for_symbol_in(_open(version), name)
        or _for_symbol_in(_open_script(), name, prefix=SCRIPT_ID_PREFIX)
    )


def _page_of(con: sqlite3.Connection, name: str) -> str | None:
    """The page id for one exact spelling: an exact title, then a reference qualifier.

    A property reference is left out: it carries no qualified name, and ranked with the rest
    it took `Button` and `Date` away from the pages of the types. A glossary term is left out
    as well: where no reference page has its title, it answered the Russian words for "value"
    and "task", which the code names its variables and members after.
    """
    exact = con.execute(
        f"SELECT id FROM pages WHERE title = ? AND NOT {_IN_NOT_SYMBOL_ROOTS} "
        "ORDER BY id LIKE 'stdlib/%' DESC, length(qualified) LIMIT 1",
        (name, *_NOT_SYMBOL_PATTERNS),
    ).fetchone()
    if exact:
        return exact["id"]
    byq = con.execute(
        "SELECT id FROM pages WHERE qualified LIKE ? AND id LIKE 'stdlib/%' "
        f"AND NOT {_IN_NOT_SYMBOL_ROOTS} ORDER BY length(qualified) LIMIT 1",
        (f"%::{name}", *_NOT_SYMBOL_PATTERNS),
    ).fetchone()
    return byq["id"] if byq else None


def member_places(
    name: str,
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> tuple[str, list[tuple[str, str]]]:
    """(the spelling the PAGES use, [(title, page id)] of the pages that define the member).

    A member has no page of its own - it is an h3 heading inside a type reference or a guide
    section that defines the generated type - so asking for one by name used to answer with
    nothing at all. Only OWN reference-page sections count: inherited lists repeat a member
    under every heir, and it is documented where it is declared.

    Both spellings are taken, and the first half of the answer is the one the pages are
    written in: an English name comes back as the Russian one the headings carry, and the
    block of the member is looked up under that. Empty for a name no type declares.
    """
    selected = _normalize_corpus(corpus)
    if selected == CORPUS_ALL:
        member, places = _member_places(name, version, CORPUS_ELEMENT)
        if not places:
            member, places = _member_places(name, version, CORPUS_SCRIPT)
            prefix = SCRIPT_ID_PREFIX
        else:
            prefix = ""
        return member, list(dict.fromkeys((place.title, prefix + place.page_id) for place in places))
    member, places = _member_places(name, version, selected)
    prefix = SCRIPT_ID_PREFIX if selected == CORPUS_SCRIPT else ""
    return member, list(dict.fromkeys((place.title, prefix + place.page_id) for place in places))


def _member_places(
    name: str,
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> tuple[str, list[_MemberPlace]]:
    """The member spelling used by its heading and every page section that defines it."""
    index = _member_index(version, corpus)
    for spelling in (name, terms.common_russian(name) if name else None):
        places = index.get(_member_key(spelling)) if spelling else None
        if places:
            return places[0].member, list(places)
    return name, []


def _member_key(name: str) -> str:
    """A member lookup key, without the empty call suffix some guide headings carry."""
    return (name or "").strip().removesuffix("()")


def member_block(html: str, member: str, section: str | set[str] | None = None) -> tuple[str, str] | None:
    """(the heading as the page writes it, the html of the member's block) - pure, no database.

    Every OVERLOAD of the member is joined: the page opens an h3 of its own for each, and one
    of them alone would document one signature out of three. The block runs to the next
    heading of any level down to h3, so the examples and the exceptions of a member (h4) stay
    with it. None when the page documents no such member of its own.
    """
    wanted = (member or "").strip().lower()
    if not wanted:
        return None
    headings = list(_HEADING_RE.finditer(html or ""))
    allowed = MEMBER_SECTIONS if section is None else {section} if isinstance(section, str) else section
    current_section: str | None = None
    title = ""
    blocks: list[str] = []
    for index, heading in enumerate(headings):
        text = _text(heading.group(2))
        if heading.group(1) != "3":
            current_section = text
            continue
        if current_section not in allowed or _member_key(text).lower() != _member_key(wanted).lower():
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(html)
        title = title or text
        blocks.append(html[heading.start():end].strip())
    return (title, "\n".join(blocks)) if blocks else None


def member_doc(
    name: str,
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> dict:
    """The documentation of a MEMBER by a (possibly qualified) name - one answer for every surface.

    `Substring` and `String.Find` alike: the hint narrows to the type it names or to the
    ancestor that DECLARES the member for it, because that is the page documenting it. The
    shapes of the answer are three, and a caller words each one in its own way:

      {}                                  nothing declares the name;
      {"member", "owners"}                several types declare it - the caller asks again,
                                          or offers the owners to choose from;
      {"member", "anchor", "block", "page"}  the page record of the declaring type, the html
                                          of the member's block and the heading id to scroll to.

    The MCP tool turns the block into text, the LSP into a hover summary and a docs-panel
    anchor - before this, each surface answered a member with whatever full-text search
    happened to rank first.
    """
    selected = _normalize_corpus(corpus)
    if selected == CORPUS_ALL:
        return (
            member_doc(name, version=version, corpus=CORPUS_ELEMENT)
            or member_doc(name, version=version, corpus=CORPUS_SCRIPT)
        )
    hint, dot, tail = (name or "").strip().rpartition(".")
    member, places = _member_places(tail if dot else (name or "").strip(), version, selected)
    if not places:
        return {}
    if dot and hint:
        places = _declaring_places(places, hint) or places
    owners = list(dict.fromkeys((place.title, place.page_id) for place in places))
    if len(owners) > 1:
        return {"member": member, "owners": [title for title, _page in owners]}
    place = places[0]
    sections = {item.section for item in places}
    rec = page(place.page_id, version, corpus=selected)
    found = member_block((rec or {}).get("html") or "", place.member, section=sections)
    if rec is None or found is None:  # pragma: no cover - the index is built from that page
        return {}
    title, block = found
    return {
        "member": title,
        "anchor": _heading_anchor(block),
        "block": block,
        "page": rec,
        "section": place.section if len(sections) == 1 else "",
    }


def _heading_anchor(block: str) -> str:
    """The id of the block's own heading - what an editor panel scrolls to. Empty when it has none."""
    match = re.search(r"<h3\b[^>]*\bid=\"([^\"]+)\"", block or "")
    return match.group(1) if match else ""


def _declaring_places(owners: list[_MemberPlace], hint: str) -> list[_MemberPlace]:
    """The places of the type `hint` names, or of the ancestor that declares the member for it.

    `Массив.Размер` names a type that only inherits the member: the page that documents it is
    the ancestor's, and answering with the whole list of unrelated owners instead would bury it.
    """
    spellings = {form.lower() for form in (hint, terms.russian(hint, "types"),
                                           terms.common_russian(hint)) if form}
    direct = [place for place in owners if place.title.lower() in spellings]
    if direct:
        return direct
    try:
        bases = dataset.load_json("stdlib.json").get("bases") or {}
    except dataset.DatasetError:  # pragma: no cover - no data, no inheritance to read
        return []
    ancestors = {ancestor.lower() for spelling in (hint, terms.russian(hint, "types"),
                                                   terms.common_russian(hint)) if spelling
                 for ancestor in bases.get(spelling) or ()}
    return [place for place in owners if place.title.lower() in ancestors]


def _member_index(
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> dict[str, tuple[_MemberPlace, ...]]:
    """The member index of the corpus/version, built once per file and rebuilt when it changes."""
    if corpus == CORPUS_SCRIPT:
        path = script_docs_root() / _DB_NAME
        if not path.is_file():
            return {}
        try:
            stat = path.stat()
        except OSError:  # pragma: no cover - the file vanished between the check and the stat
            return {}
        return _member_index_cached(str(path), stat.st_mtime, stat.st_size, None)
    if not available(version, CORPUS_ELEMENT):
        return {}
    from xbsl import data_storage
    resolved = dataset.resolve_version(version)
    shared = data_storage.manifest(dataset.data_root(), resolved)
    path = data_storage.catalog_path(dataset.data_root(), shared) if shared is not None else Path(dataset.data_file(_DB_NAME, version))
    try:
        stat = path.stat()
    except OSError:  # pragma: no cover - the file vanished between the check and the stat
        return {}
    return _member_index_cached(str(path), stat.st_mtime, stat.st_size, resolved if shared is not None else None)


@lru_cache(maxsize=4)
def _member_index_cached(path: str, mtime: float, size: int, version: str | None = None) -> dict[str, tuple[_MemberPlace, ...]]:
    """{member: (place, ...)} over member sections of reference pages and guides.

    Keyed by the file's own stamp the way the library archives are (libs.py): the database is
    regenerated in place by the extractor, and a long-lived server must not keep answering
    from an index built over the previous one. The walk reads the documentation whole rather
    than guessing with a full-text query, which would
    also match the pages that merely MENTION the word.
    """
    del mtime, size  # the stamp is the cache key, nothing else
    index: dict[str, list[_MemberPlace]] = {}
    con = _open(version) if version is not None else sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT id, title, kind, html FROM pages").fetchall()
    finally:
        con.close()
    for row in rows:
        section = ""
        for heading in _HEADING_RE.finditer(row["html"] or ""):
            text = _text(heading.group(2))
            if heading.group(1) != "3":
                section = text
                continue
            is_reference_member = row["kind"] == "type" and section in MEMBER_SECTIONS
            is_topic_member = row["kind"] != "type" and _TOPIC_MEMBER_SECTION_RE.match(section)
            if not (is_reference_member or is_topic_member):
                continue
            place = _MemberPlace(row["title"], row["id"], section, text)
            places = index.setdefault(_member_key(text), [])
            if place not in places:
                places.append(place)
    return {name: tuple(sorted(places)) for name, places in index.items()}


def plain_text(html: str) -> str:
    """Cleaned HTML as plain text: tags dropped, entities decoded, line breaks kept (pure).

    The line breaks matter: a constructor signature in a code block lists one parameter per
    line, and folded into one line it stops being readable. `_text` is the folded form for
    titles and summaries.
    """
    return unescape(_TAG_RE.sub(" ", html or "")).strip()


def _text(html: str) -> str:
    """Plain text with the whitespace folded - a title or a sentence of prose."""
    return _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html or ""))).strip()


def sections(html: str) -> list[tuple[str, str]]:
    """The page split by its section headings: [(title, html)], the head first (pure - no database).

    A reference page reads: the h1 title, the qualified name and the availability, the
    description, then h2 sections (the constructors, properties, methods, the inherited lists)
    with the members as h3 inside them. The head - what stands between the page's own h1 and the
    first section - comes first under HEAD_TITLE; every section's html starts at its heading.
    A page without section headings is its head alone. Titles are plain text.
    """
    html = html or ""
    headings = list(_SECTION_RE.finditer(html))
    start = 0
    if headings and headings[0].group(1) == "1" and not html[: headings[0].start()].strip():
        start = headings[0].end()  # the page's own title is not a section
        headings = headings[1:]
    first = headings[0].start() if headings else len(html)
    out = [(HEAD_TITLE, html[start:first].strip())]
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(html)
        out.append((_text(heading.group(2)), html[heading.start():end].strip()))
    return out


def find_section(html: str, name: str) -> tuple[str, str] | None:
    """The section `name` of the page - (title, html) - or None when there is no such section.

    The title is compared case-insensitively; an English name of a standard section
    (SECTION_ALIASES) is taken as well. HEAD_TITLE / "description" answers with the head.
    """
    wanted = (name or "").strip().lower()
    wanted = SECTION_ALIASES.get(wanted, wanted).lower()
    if not wanted:
        return None
    for title, body in sections(html):
        if title.lower() == wanted:
            return title, body
    return None


def description(html: str) -> str:
    """The description of a page as folded plain text, without the preamble (pure - no database).

    Read from the head: the qualified name and the availability that open a reference page
    are dropped, and so is everything from the first bold caption on (the comparison, the
    literals - facts that are not prose). A topic that keeps its description under a first
    general-description heading (_TOPIC_DESCRIPTION) is read from that section. Empty when
    the page has no text.
    """
    for title, body in sections(html):
        if title == HEAD_TITLE:
            body = _CODE_PREAMBLE_RE.sub("", body, count=1)
        elif title == _TOPIC_DESCRIPTION:
            body = _SECTION_RE.sub("", body, count=1)  # the heading itself
        else:
            break  # a section that is not the description - the head was empty
        text = _TEXT_PREAMBLE_RE.sub("", _text(_BOLD_CAPTION_RE.split(body, maxsplit=1)[0]))
        if text:
            return text
    return ""


def summarize(html: str, limit: int = 300) -> str:
    """The opening of the description: whole sentences within `limit` characters (pure).

    Sentences are taken from `description` while they fit; when not even the first one does,
    it is cut at a word boundary and marked with "...". A non-positive limit lifts the cut.
    Empty when the page has no description.
    """
    text = description(html)
    if not text or limit <= 0:
        return text
    taken = ""
    for sentence in _SENTENCE_RE.split(text):
        candidate = f"{taken} {sentence}" if taken else sentence
        if len(candidate) > limit:
            break
        taken = candidate
    if taken:
        return taken
    head = text[:limit]
    cut = head.rsplit(" ", 1)[0] if " " in head else head
    return cut.rstrip(" ,;:") + "..."


def _summarize(html: str) -> str:
    """One-sentence description from a page's cleaned HTML (pure - no database) - the tooltip's line."""
    text = description(html)
    return _SENTENCE_RE.split(text, maxsplit=1)[0][:240] if text else ""


def summary(doc_id: str, version: str | None = None, corpus: str | None = None) -> str:
    """A one-sentence plain-text description of a page - the metadata-tree category tooltip."""
    rec = page(doc_id, version, corpus=corpus)
    return _summarize(rec.get("html") or "") if rec else ""


def _script_asset(asset_id: str) -> bytes | None:
    root = script_docs_root().resolve()
    target = (root / asset_id).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target.read_bytes()


def asset(
    asset_id: str,
    version: str | None = None,
    corpus: str = CORPUS_ELEMENT,
) -> dict | None:
    """Image bytes by its id (`assets/...`) with mime - a file next to the database, or None.

    Images are stored not in the database but as files in `<root>/<version>/assets/...`
    (git-lfs) or `<script_root>/assets/...`. The path is confined to the assets subdirectory.
    """
    selected, raw_id = _split_doc_id(asset_id, corpus)
    if not raw_id.startswith("assets/") or ".." in raw_id or "\\" in raw_id:
        return None
    content: bytes | None = None
    if selected in (CORPUS_ELEMENT, CORPUS_ALL):
        try:
            ver = dataset.resolve_version(version)
        except dataset.DatasetError:
            ver = None
        if ver is not None:
            from xbsl import data_storage
            content = data_storage.asset(dataset.data_root(), ver, raw_id)
    if content is None and selected in (CORPUS_SCRIPT, CORPUS_ALL):
        content = _script_asset(raw_id)
    if content is None:
        return None
    return {
        "id": asset_id,
        "mime": _MIME.get(Path(raw_id).suffix.lower(), "application/octet-stream"),
        "bytes": content,
    }
