"""Extract 1C:Element documentation from the distribution into docs.sqlite (pages, index, tree).

Inside the server-with-IDE .car the documentation lives as a static site (Docusaurus) under
`data/docs/help/ru/`. Here it is assembled into a single SQLite database:

- `pages(id, kind, title, qualified, availability, url, html)` - a page per document;
  id is the URL path without the site prefix (`stdlib/element/xbsl/Std/Collections/Array_ru`,
  `topics/project-element-names-standard`);
- `pages_fts` - an FTS5 virtual table (title, qualified, text) for full-text search;
- `tree(node, parent, ord, label, page, kind)` - the curated "Содержание" tree, as on the site:
  several section tabs (guides and references), with categories and page links inside.
- `assets(id, mime, bytes)` - page images.

The tree structure is taken from the Docusaurus sidebar data (JSON in the site's JS bundle), not
from the paths - which is why it matches the site. The (uniform) page markup is cleaned with
string replaces: cut out the content block, flatten code, unwrap wrappers, rewrite internal links
into the `#<id>` scheme. HTML is stored cleaned - the panel renders it as is, MCP serves text.

The 1C help is copyrighted - the database goes into the private bundle (like stdlib.json) and
does not ship to PyPI.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import zipfile
from html import escape, unescape
from pathlib import Path

from xbsl.extract import _distro

# Root of the static help site in the archive and the prefix by which the site addresses its root.
SITE_ROOT = "data/docs/help/ru/"
SITE_PREFIX = "/docs/help/"
STD_BASE = SITE_ROOT + "stdlib/element/xbsl/Std/"  # the type reference: taken in full
# Presets for standalone Docusaurus documentation sites such as 1C:Element.Script.
SCRIPT_SITE_PREFIX = "/console/help/lang/docs/"
SCRIPT_STD_PREFIX = "stdlib/Std/"
SCRIPT_SIDEBARS = [
    ("developer", "Язык 1С:Элемент"),
    ("stdlibScript", "Типы языка 1С:Элемент.Скрипт"),
    ("glossary", "Глоссарий"),
    ("releaseHistory", "История изменений"),
]
# Pages that are not part of the reference or guides when a mirror has no sidebar bundle.
_NON_DOC_ROOTS = frozenset({"blog", "markdown-page", "search"})
# The template namespace "типы вашего проекта" (ИмяРазработчика::ИмяПроекта::...) is placeholders,
# not a real reference; it goes into neither the tree nor the database.
_TEMPLATE_NS = "stdlib/element/xbsl/DeveloperName"

# Site section tabs that go into the tree (sidebar key -> label), in the order of the site menu.
# The server management REST API (console) is 534 endpoints with no bearing on writing code, so
# it is not included. The property references of project elements, interface components and the
# integration process schema are panels of their own, and so is the glossary: the pages of those
# references link to its terms. A panel the bundle lacks simply yields no section - a missing key
# is skipped below.
SIDEBARS = [
    ("developer", "Руководство разработчика"),
    ("administrator", "Руководство администратора"),
    ("xbslStdlib", "Типы языка 1С:Элемент"),
    ("projectElementsStdlib", "Свойства элементов проекта"),
    ("interfaceComponentsStdlib", "Свойства компонентов интерфейса"),
    ("integrationProcessSchemaStdlib", "Схема процесса интеграции"),
    ("xbqlStdlib", "Язык запросов"),
    ("glossary", "Глоссарий"),
]

# The canonical docs site address comes from the sitemap; the fallback is the Element cloud.
_SITEMAP = SITE_ROOT + "sitemap.xml"
_DEFAULT_ORIGIN = "https://1cmycloud.com"
_LOC_RE = re.compile(r"<loc>\s*(https?://[^/\s<]+)")

_REGION_START = '<div class="theme-doc-markdown markdown">'
_REGION_END_RE = re.compile(r'<footer class="theme-doc-footer|<nav class="pagination-nav|</article>')

# Content tags that are kept (their attributes get stripped); links are handled separately.
_KEEP = "h1|h2|h3|h4|h5|p|ul|ol|li|strong|em|code|hr|br|blockquote|table|thead|tbody|tr|th|td"

_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_SVG_RE = re.compile(r"<svg\b.*?</svg>", re.S)
_PRE_RE = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.S)
_BR_RE = re.compile(r"<br\s*/?>")
_IMG_RE = re.compile(r'<img\b[^>]*?\bsrc="([^"]*)"[^>]*>')
_IMG_BARE_RE = re.compile(r'<img\b(?![^>]*\bsrc="assets/)[^>]*>')  # already rewritten stay put
_ASSET_REF_RE = re.compile(r'<img src="(assets/[^"]+)"')
_HASHLINK_RE = re.compile(r'<a\b[^>]*class="[^"]*hash-link[^"]*"[^>]*>.*?</a>', re.S)
_LINK_RE = re.compile(r'<a\b[^>]*?\bhref="([^"]*)"[^>]*>')
_BARE_A_RE = re.compile(r"<a\b(?![^>]*\bhref=)[^>]*>")  # links without href
_KEEP_RE = re.compile(rf"<(/?)(?:{_KEEP})\b[^>]*>")
_UNWRAP_RE = re.compile(r"</?(?:div|header|span|nav|button|time|meta|footer|figure|section)\b[^>]*>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_CODE_SLOT_RE = re.compile(r"\x00(\d+)\x00")  # placeholder of a stashed code block
# Control characters, zero-widths and the soft hyphen - the markup has them inside words,
# silently corrupting both the text and the index (e.g. "Аннот\x00ации"); cut them out on input.
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f​‌‍﻿­]")

# Card grids (`docs-cards`): the site lays them out with CSS, and unwrapped they run together - the
# links of a grid into one word, a card header into the text after it - while the icon that marks an
# example as right or wrong is an image the extraction drops. Link cards become a list, the icon of an
# example becomes a label, the header of any other card becomes a paragraph of its own.
_LINK_CARD_RE = re.compile(
    r'<div class="docs-card"><a class="docs-card__wrapping-link" href="([^"]*)">(.*?)</a></div>', re.S
)
_CARD_HEADER_RE = re.compile(r'<div class="docs-card__header">(.*?)</div>', re.S)
_CARD_LIST_RE = re.compile(r'<div class="docs-cards(?: [^"]*)?">((?:\s*<li>.*?</li>)+)\s*</div>', re.S)
_VERDICT_ICON_RE = re.compile(r'<img\b[^>]*\bsrc="[^"]*/(in)?correct-32\.svg"[^>]*>')
# A code fragment of a card: one div per line, the indentation given as a left padding of 20px a step.
_FRAGMENT_RE = re.compile(
    r'<div class="docs-card__code-fragment">'
    r'(?:<div class="docs-card__code-fragment-vertical-line[^"]*"></div>)?'
    r'<div class="docs-card__code-fragment-content">'
    r'((?:<div class="docs-card__code-fragment-line"[^>]*>.*?</div>)*)</div></div>',
    re.S,
)
_FRAGMENT_LINE_RE = re.compile(
    r'<div class="docs-card__code-fragment-line"(?: style="padding-left:(\d+)px")?>(.*?)</div>', re.S
)

_QUALIFIED_RE = re.compile(r"<code>(Стд(?:::[^<]+)*)</code>")
#: Reference (type/member) pages, told from the guide topics by their path in the site.
_REFERENCE_PREFIX = "stdlib/"
_AVAIL_RE = re.compile(r"Доступность:\s*([^<]+?)\s*</code>")
_H1_RE = re.compile(r"<h1>(.*?)</h1>", re.S)
# Section headings (with the id anchor kept) - for the page's outline in the tree.
_HEADING_RE = re.compile(r'<(h[23]) id="([^"]+)">(.*?)</\1>', re.S)


def _headings(html: str) -> list[tuple[int, str, str]]:
    """Page sections: (level 2/3, id anchor, text) in document order."""
    out: list[tuple[int, str, str]] = []
    for tag, anchor, inner in _HEADING_RE.findall(html):
        text = unescape(_TAG_RE.sub("", inner)).strip()
        if text:
            out.append((int(tag[1]), anchor, text))
    return out


def _rewrite_href(href: str, site_prefix: str = SITE_PREFIX) -> str:
    """Internal site link `<site_prefix><path>` -> `#<path>` (page id); the rest is left alone."""
    if not href.startswith(site_prefix):
        return href
    rest = href[len(site_prefix):]
    anchor = ""
    if "#" in rest:
        rest, anchor = rest.split("#", 1)
        anchor = "#" + anchor
    return "#" + rest.strip("/") + anchor


def _flatten_pre(m: re.Match) -> str:
    """A Prism/rouge code block -> `<pre><code>text</code></pre>` (spans dropped, <br> -> newline)."""
    inner = _BR_RE.sub("\n", m.group(1))
    code = unescape(_TAG_RE.sub("", inner)).strip("\n")  # a trailing <br> yields an extra newline
    return "<pre><code>" + escape(code) + "</code></pre>"


def _rewrite_img(m: re.Match, site_prefix: str = SITE_PREFIX) -> str:
    """<img src="<site_prefix>assets/X.png"> -> <img src="assets/X.png">; no usable src -> dropped."""
    src = unescape(m.group(1))
    if src.startswith(site_prefix):
        return f'<img src="{escape(src[len(site_prefix):])}">'  # -> assets/...
    return ""


def _flat(html: str) -> str:
    """Markup reduced to its text on one line (tags dropped, whitespace collapsed)."""
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", html)).strip()


def _fragment_code(content: str) -> str:
    """The lines of a card's code fragment as a code block, a padding step of 20px = four spaces."""
    lines = [
        " " * (4 * (int(pad or 0) // 20)) + unescape(_TAG_RE.sub("", text))
        for pad, text in _FRAGMENT_LINE_RE.findall(content)
    ]
    return "<pre><code>" + escape("\n".join(lines)) + "</code></pre>"


def _cards(region: str, keep_code) -> str:
    """Card grids as markup that stays readable once the wrappers are unwrapped (see _LINK_CARD_RE).

    `keep_code` stashes a finished code block and returns its placeholder, so that the whitespace
    normalization of the region does not flatten the lines of a card's code fragment.
    """

    def link_card(m: re.Match) -> str:
        # A link card -> a list item: the header is the link, the rest of the card follows a dash.
        href, inner = m.group(1), m.group(2)
        codes = "".join(keep_code(_fragment_code(f.group(1))) for f in _FRAGMENT_RE.finditer(inner))
        inner = _FRAGMENT_RE.sub(" ", inner)
        header = _CARD_HEADER_RE.search(inner)
        title = _flat(header.group(1)) if header else ""
        rest = _flat(_CARD_HEADER_RE.sub(" ", inner, count=1)) if header else _flat(inner)
        if not title:
            title, rest = rest, ""
        item = f'<a href="{href}">{title}</a>' + (f" – {rest}" if rest else "")
        return f"<li>{item}{codes}</li>"

    region = _LINK_CARD_RE.sub(link_card, region)
    region = _FRAGMENT_RE.sub(lambda f: keep_code(_fragment_code(f.group(1))), region)
    region = _CARD_LIST_RE.sub(r"<ul>\1</ul>", region)
    region = _VERDICT_ICON_RE.sub(
        lambda m: f"<p><strong>{'Неправильно' if m.group(1) else 'Правильно'}:</strong></p>", region
    )
    return _CARD_HEADER_RE.sub(r"<p><strong>\1</strong></p>", region)


def _clean(raw: str, site_prefix: str = SITE_PREFIX) -> tuple[str, str]:
    """Cleaned content-block HTML and flat text for the index (both empty if there is no block)."""
    start = raw.find(_REGION_START)
    if start < 0:
        return "", ""
    me = _REGION_END_RE.search(raw, start)
    region = raw[start: me.start() if me else len(raw)]

    # Code blocks are stashed into placeholders before whitespace normalization - otherwise _WS_RE
    # eats the newlines and indentation inside examples (vital for YAML). Restored at the very end.
    codes: list[str] = []

    def _keep(block: str) -> str:
        codes.append(block)
        return f"\x00{len(codes) - 1}\x00"

    region = _PRE_RE.sub(lambda m: _keep(_flatten_pre(m)), region)
    region = _cards(region, _keep)                  # before the images: a verdict icon is an image
    region = _COMMENT_RE.sub("", region)
    region = _SVG_RE.sub("", region)
    region = _IMG_RE.sub(lambda m: _rewrite_img(m, site_prefix), region)  # keep the image (src -> asset id)
    region = _IMG_BARE_RE.sub("", region)           # drop an image without a usable src
    region = _HASHLINK_RE.sub("", region)
    region = _LINK_RE.sub(
        lambda m: f'<a href="{escape(_rewrite_href(unescape(m.group(1)), site_prefix))}">', region
    )
    region = _BARE_A_RE.sub("<a>", region)          # links without href
    region = _KEEP_RE.sub(_strip_attrs, region)     # strip attributes off the kept tags
    region = _UNWRAP_RE.sub("", region)             # unwrap the structural wrappers
    region = _WS_RE.sub(" ", region).strip()
    html = _CODE_SLOT_RE.sub(lambda m: codes[int(m.group(1))], region)  # put the code blocks back

    text = _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html))).strip()
    return html, text


def _strip_attrs(m: re.Match) -> str:
    """<h2 class=... id=x> -> <h2 id=x>, the rest -> <tag> (headings keep their section id anchor)."""
    tag = m.group(0)
    slash = m.group(1)
    name = tag[1 + len(slash):].split()[0].rstrip(">/")
    if not slash and name in ("h2", "h3", "h4", "h5"):
        mid = re.search(r'\bid="([^"]+)"', tag)
        if mid:
            return f'<{name} id="{mid.group(1)}">'
    return f"<{slash}{name}>"


def _kind(text: str) -> str:
    if "Иерархия типа" in text or "Базовые типы" in text:
        return "type"
    if "Места применения" in text:
        return "annotation"
    if "Синтаксис" in text and "Параметры" in text:
        return "method"
    return "member"


def _record(
    entry: str,
    raw: str,
    origin: str,
    *,
    site_root: str = SITE_ROOT,
    site_prefix: str = SITE_PREFIX,
) -> dict | None:
    """A structured page record, or None if there is no content block."""
    raw = _CTRL_RE.sub("", raw)  # control characters corrupt the text, the index and titles
    raw = _distro.normalize_markup(raw)  # the parsers below expect unminified markup
    html, text = _clean(raw, site_prefix=site_prefix)
    if not html:
        return None
    rel = entry[len(site_root):] if entry.startswith(site_root) else entry
    doc_id = rel.rsplit("/", 1)[0] if "/" in rel else ""  # the URL path without /index.html
    if not doc_id:
        return None
    mh = _H1_RE.search(html)
    title = unescape(_TAG_RE.sub("", mh.group(1)).strip()) if mh else doc_id.rsplit("/", 1)[-1]
    # The qualified name is a property of a REFERENCE page (it stands in its header); on a
    # guide topic the same pattern matches the first `Std::...` its prose quotes, and that
    # borrowed qualifier would then answer symbol lookups (`Add` -> a breakpoint topic).
    mq = _QUALIFIED_RE.search(raw) if doc_id.startswith(_REFERENCE_PREFIX) else None
    ma = _AVAIL_RE.search(raw)
    return {
        "id": doc_id,
        "kind": _kind(text),
        "title": title,
        "qualified": mq.group(1) if mq else "",
        "availability": ma.group(1).strip() if ma else "",
        "url": f"{origin.rstrip('/')}{site_prefix}{doc_id}/",
        "html": html,
        "text": text,
        "headings": _headings(html),
    }


class _DocSource:
    """Unified read-only view over a documentation site stored in a zip archive or a directory."""

    def namelist(self) -> list[str]:
        raise NotImplementedError

    def read(self, name: str) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self) -> _DocSource:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class _ZipSource(_DocSource):
    def __init__(self, path: Path) -> None:
        self._zip = zipfile.ZipFile(path)
        self._by_name = {
            info.filename.replace("\\", "/"): info.filename
            for info in self._zip.infolist()
            if not info.is_dir()
        }

    def namelist(self) -> list[str]:
        return list(self._by_name)

    def read(self, name: str) -> bytes:
        if name not in self._by_name:
            raise KeyError(name)
        return self._zip.read(self._by_name[name])

    def close(self) -> None:
        self._zip.close()


class _DirSource(_DocSource):
    def __init__(self, root: Path) -> None:
        self._root = root
        self._names = sorted(
            item.relative_to(root).as_posix() for item in root.rglob("*") if item.is_file()
        )
        self._name_set = set(self._names)

    def namelist(self) -> list[str]:
        return list(self._names)

    def read(self, name: str) -> bytes:
        if name not in self._name_set:
            raise KeyError(name)
        return (self._root / name).read_bytes()


def _open_source(path: Path) -> _DocSource:
    return _DirSource(path) if path.is_dir() else _ZipSource(path)


def _normalize_site_root(site_root: str) -> str:
    cleaned = site_root.replace("\\", "/").strip("/")
    return cleaned + "/" if cleaned else ""


def _normalize_site_prefix(site_prefix: str) -> str:
    cleaned = site_prefix.strip("/")
    return f"/{cleaned}/" if cleaned else "/"


def _detect_site_root(names: list[str], site_prefix: str, std_prefix: str = "") -> str:
    """Locate the site root inside a mirror directory or zip archive when not specified explicitly."""
    markers = []
    if std_prefix:
        markers.append(std_prefix.strip("/") + "/")
    prefix_tail = site_prefix.strip("/")
    if prefix_tail:
        markers.append(prefix_tail + "/")
    markers.append("assets/js/")
    for marker in markers:
        for name in names:
            idx = name.find(marker)
            if idx < 0:
                continue
            if marker == prefix_tail + "/":
                candidate = name[:idx + len(marker)]
            else:
                candidate = name[:idx]
            if candidate and not candidate.endswith("/"):
                continue
            return candidate
    return ""


def _origin(
    z: zipfile.ZipFile | _DocSource,
    site_root: str = SITE_ROOT,
    default_origin: str = _DEFAULT_ORIGIN,
) -> str:
    """Docs site scheme+host from the sitemap (for links to the source); falls back to default."""
    try:
        raw = z.read(site_root + "sitemap.xml").decode("utf-8", "replace")
    except KeyError:
        return default_origin
    m = _LOC_RE.search(raw)
    return m.group(1) if m else default_origin


# --- curated tree from the Docusaurus sidebar -----------------------------------------

def _sidebar_js(
    z: zipfile.ZipFile | _DocSource,
    site_root: str = SITE_ROOT,
    sidebar_keys: tuple[str, ...] = ("xbslStdlib", "developer"),
) -> str | None:
    """Contents of the site's JS bundle with sidebar data (found by a recognizable key)."""
    markers = tuple(f'"{key}":[{{"type"' for key in sidebar_keys)
    js_prefix = site_root + "assets/js/"
    for name in z.namelist():
        if name.startswith(js_prefix) and name.endswith(".js"):
            raw = z.read(name).decode("utf-8", "replace")
            if any(marker in raw for marker in markers):
                return raw
    return None


def _balanced_array(raw: str, start: int) -> str:
    """String-aware bracket balancing from '[' to the matching ']'."""
    depth = 0
    instr = esc = False
    for i in range(start, len(raw)):
        c = raw[i]
        if instr:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                instr = False
        elif c == '"':
            instr = True
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return raw[start:i + 1]
    return raw[start:]


#: A JavaScript `\xHH` escape that is not itself the tail of an escaped backslash.
_JS_HEX_ESCAPE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\x([0-9A-Fa-f]{2})")
#: `\'` - a quote escaped for a JavaScript string in single quotes.
_JS_QUOTE_ESCAPE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\'")


def _json_escapes(text: str) -> str:
    """JavaScript escapes JSON does not accept, in its spelling: `\\xab` -> `\\u00ab`, `\\'` -> `'`."""
    text = _JS_HEX_ESCAPE_RE.sub(lambda m: m.group(1) + "\\u00" + m.group(2), text)
    return _JS_QUOTE_ESCAPE_RE.sub(lambda m: m.group(1) + "'", text)


def _sidebar_items(js: str, key: str) -> list | None:
    """The parsed sidebar items array by its key, or None.

    The bundle sometimes over-escapes quotes in a label (`\\"` instead of `\"`, e.g. in
    'Ключевое слово "ничто"') - valid JSON breaks on that, so on error a repair is attempted.
    A newer bundle also writes some characters as JavaScript escapes JSON does not know
    (`\xab` for a guillemet, `\'`), and the last repair turns them into the JSON spelling.
    """
    anchor = f'"{key}":['
    i = js.find(anchor)
    if i < 0:
        return None
    arr = _balanced_array(js, i + len(anchor) - 1)  # from the '[' position
    repaired = arr.replace('\\\\"', '\\"')
    for candidate in (arr, repaired, _json_escapes(repaired)):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    return None


def _href_to_page(href: str, site_prefix: str = SITE_PREFIX) -> str | None:
    """A sidebar link URL -> page id (as in pages), or None for an external link."""
    if not href or not href.startswith(site_prefix):
        return None
    return href[len(site_prefix):].strip("/") or None


def _collect_hrefs(items: list, out: set[str], site_prefix: str = SITE_PREFIX) -> None:
    """Collect all page hrefs referenced by a sidebar subtree (except the template namespace)."""
    for it in items:
        page = _href_to_page(it.get("href", ""), site_prefix=site_prefix)
        if page and page.startswith(_TEMPLATE_NS):
            continue  # template placeholders are skipped along with their subtree
        if page:
            out.add(page)
        kids = it.get("items")
        if isinstance(kids, list):
            _collect_hrefs(kids, out, site_prefix=site_prefix)


# --- database -----------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE pages (
    id TEXT PRIMARY KEY, kind TEXT, title TEXT, qualified TEXT,
    availability TEXT, url TEXT, html TEXT
);
CREATE VIRTUAL TABLE pages_fts USING fts5(
    id UNINDEXED, title, qualified, text, tokenize='unicode61 remove_diacritics 0'
);
CREATE TABLE tree (node INTEGER PRIMARY KEY, parent INTEGER, ord INTEGER, label TEXT, page TEXT, anchor TEXT, kind TEXT);
CREATE INDEX tree_parent ON tree(parent);
"""


def _build_from_source(
    source: _DocSource,
    out: Path,
    *,
    site_root: str,
    site_prefix: str,
    std_prefix: str,
    sidebars_spec: list[tuple[str, str]],
    origin_override: str | None = None,
) -> tuple[int, int]:
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    assets_dir = out.parent / "assets"  # images sit next to the database as files; old ones purged
    if assets_dir.exists():
        shutil.rmtree(assets_dir)
    con = sqlite3.connect(out)
    _assert_fts5(con)
    con.executescript(_SCHEMA)
    try:
        origin = origin_override or _origin(source, site_root=site_root)
        names = set(source.namelist())

        # Parse the site sidebars: their structure is what becomes the contents tree.
        sidebar_keys = tuple(key for key, _ in sidebars_spec)
        js = _sidebar_js(source, site_root=site_root, sidebar_keys=sidebar_keys)
        sidebars: list[tuple[str, list]] = []
        for key, label in sidebars_spec:
            items = _sidebar_items(js, key) if js else None
            if items:
                sidebars.append((label, items))

        # Pages to extract: everything the sidebars reference, plus the whole type reference
        # (the sidebar has categories and types only; member pages are needed for search and links).
        wanted: set[str] = set()
        for _label, items in sidebars:
            _collect_hrefs(items, wanted, site_prefix=site_prefix)
        if std_prefix:
            full_std = site_root + std_prefix.strip("/") + "/"
            for e in names:
                if e.startswith(full_std) and e.endswith("/index.html"):
                    wanted.add(e[len(site_root):].rsplit("/", 1)[0])
        elif not wanted:
            # Mirror without sidebar metadata: index every non-utility page under site_root.
            for e in names:
                if e.startswith(site_root) and e.endswith("/index.html"):
                    rel = e[len(site_root):]
                    if "/" not in rel:
                        continue
                    doc_id = rel.rsplit("/", 1)[0]
                    if doc_id.split("/", 1)[0] not in _NON_DOC_ROOTS:
                        wanted.add(doc_id)

        asset_ids: set[str] = set()
        page_headings: dict[str, list] = {}  # page id -> its sections (for the tree outline)
        pages = 0
        for doc_id in sorted(wanted):
            entry = site_root + doc_id + "/index.html"
            if entry not in names:
                continue  # a link to a missing page (an external section) - skip
            rec = _record(
                entry,
                source.read(entry).decode("utf-8", "replace"),
                origin,
                site_root=site_root,
                site_prefix=site_prefix,
            )
            if rec is None:
                continue
            con.execute(
                "INSERT OR IGNORE INTO pages(id, kind, title, qualified, availability, url, html)"
                " VALUES(?,?,?,?,?,?,?)",
                (rec["id"], rec["kind"], rec["title"], rec["qualified"],
                 rec["availability"], rec["url"], rec["html"]),
            )
            con.execute(
                "INSERT INTO pages_fts(id, title, qualified, text) VALUES(?,?,?,?)",
                (rec["id"], rec["title"], rec["qualified"], rec["text"]),
            )
            asset_ids.update(_ASSET_REF_RE.findall(rec["html"]))
            if rec["headings"]:
                page_headings[rec["id"]] = rec["headings"]
            pages += 1

        _write_assets(source, asset_ids, out.parent, site_root=site_root)
        nodes = _build_tree(con, sidebars, page_headings, site_prefix=site_prefix)
        con.execute("INSERT INTO pages_fts(pages_fts) VALUES('optimize')")
        con.commit()
    finally:
        con.close()
    return pages, nodes


def build(dist: Path, out: Path) -> tuple[int, int]:
    car = _distro.find_car(dist)
    with _ZipSource(car) as source:
        return _build_from_source(
            source,
            out,
            site_root=SITE_ROOT,
            site_prefix=SITE_PREFIX,
            std_prefix="stdlib/element/xbsl/Std/",
            sidebars_spec=SIDEBARS,
        )


def build_site(
    site: Path,
    out: Path,
    *,
    site_root: str = "",
    site_prefix: str = SCRIPT_SITE_PREFIX,
    std_prefix: str = SCRIPT_STD_PREFIX,
    sidebars: list[tuple[str, str]] | None = None,
    origin: str | None = None,
) -> tuple[int, int]:
    """Build docs.sqlite from a static Docusaurus mirror (directory or zip archive)."""
    prefix = _normalize_site_prefix(site_prefix)
    spec = list(SCRIPT_SIDEBARS if sidebars is None else sidebars)
    with _open_source(site) as source:
        root = (
            _normalize_site_root(site_root)
            if site_root
            else _detect_site_root(source.namelist(), prefix, std_prefix)
        )
        return _build_from_source(
            source,
            out,
            site_root=root,
            site_prefix=prefix,
            std_prefix=std_prefix,
            sidebars_spec=spec,
            origin_override=origin,
        )


def _build_tree(
    con: sqlite3.Connection,
    sidebars: list[tuple[str, list]],
    page_headings: dict[str, list],
    site_prefix: str = SITE_PREFIX,
) -> int:
    """Lay sidebars out into the tree table: tab -> categories -> pages -> their sections (headings)."""
    counter = [0]

    def add(parent: int | None, ordinal: int, label: str, page: str | None, anchor: str | None, kind: str) -> int:
        counter[0] += 1
        node = counter[0]
        con.execute(
            "INSERT INTO tree(node, parent, ord, label, page, anchor, kind) VALUES(?,?,?,?,?,?,?)",
            (node, parent, ordinal, label, page, anchor, kind),
        )
        return node

    def add_headings(parent_node: int, page: str) -> None:
        """Page sections (h2/h3) under its link node; h3s nest under the preceding h2."""
        h2_node: int | None = None
        h2_ord = h3_ord = 0
        for level, anchor, text in page_headings.get(page, []):
            if level == 2:
                h2_node = add(parent_node, h2_ord, text, page, anchor, "heading")
                h2_ord += 1
                h3_ord = 0
            elif h2_node is not None:
                add(h2_node, h3_ord, text, page, anchor, "heading")
                h3_ord += 1
            else:
                add(parent_node, h2_ord, text, page, anchor, "heading")  # an h3 with no h2 - top level
                h2_ord += 1

    def walk(items: list, parent: int) -> None:
        for i, it in enumerate(items):
            page = _href_to_page(it.get("href", ""), site_prefix=site_prefix)
            if page and page.startswith(_TEMPLATE_NS):
                continue  # the template namespace stays out of the tree
            label = (it.get("label") or "").strip()
            kids = it.get("items")
            kind = "category" if it.get("type") == "category" else "link"
            node = add(parent, i, label, page, None, kind)
            if isinstance(kids, list):
                walk(kids, node)
            elif page:
                add_headings(node, page)  # a leaf link gets its page sections expanded

    for i, (label, items) in enumerate(sidebars):
        root = add(None, i, label, None, None, "section")
        walk(items, root)
    return counter[0]


def _write_assets(
    z: zipfile.ZipFile | _DocSource,
    asset_ids: set[str],
    dest_dir: Path,
    site_root: str = SITE_ROOT,
) -> None:
    """Write the page images as files next to the database (id = the `assets/...` path).

    Files rather than blobs in the database: the names are content-hashed, git-lfs deduplicates
    identical ones across versions, and docs.sqlite itself stays compact. An asset missing
    from the archive is skipped - its image simply will not show.
    """
    for aid in sorted(asset_ids):
        try:
            data = z.read(site_root + aid)
        except KeyError:
            continue
        target = dest_dir / aid
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _assert_fts5(con: sqlite3.Connection) -> None:
    try:
        con.execute("CREATE VIRTUAL TABLE _t USING fts5(x)")
        con.execute("DROP TABLE _t")
    except sqlite3.OperationalError as e:
        raise SystemExit(f"В этой сборке SQLite нет FTS5: {e}")


def _parse_sidebars(values: list[str]) -> list[tuple[str, str]]:
    parsed: list[tuple[str, str]] = []
    for raw in values:
        if "=" not in raw:
            raise SystemExit(f"Неверный формат --sidebar '{raw}': ожидается КЛЮЧ=Подпись")
        key, label = raw.split("=", 1)
        parsed.append((key.strip(), label.strip()))
    return parsed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog=_distro.prog_name("python -m xbsl.extract.docs"),
        description="Извлечь документацию Элемента или зеркало сайта Docusaurus в docs.sqlite",
    )
    ap.add_argument("--dist", help="каталог дистрибутива 1С:Элемент (с .car сервера-с-IDE)")
    ap.add_argument("--site", help="каталог или zip зеркала сайта документации (Docusaurus)")
    ap.add_argument("--site-root", default="", help="корневой каталог сайта внутри зеркала (автоопределение, если пусто)")
    ap.add_argument("--site-prefix", default=SCRIPT_SITE_PREFIX, help="URL-префикс сайта в зеркале")
    ap.add_argument("--std-prefix", default=SCRIPT_STD_PREFIX, help="подкаталог справочника типов внутри зеркала")
    ap.add_argument("--origin", default=None, help="схема и хост для ссылок на первоисточник")
    ap.add_argument("--sidebar", action="append", default=[], metavar="КЛЮЧ=Подпись",
                    help="раздел меню сайдбара для дерева (повторяемый; по умолчанию разделы 1С:Элемент.Скрипт)")
    ap.add_argument("--element-version", help="версия Элемента (если не из дистрибутива)")
    ap.add_argument("--no-default", action="store_true", help="не делать эту версию версией по умолчанию")
    ap.add_argument("--out", help="переопределить путь docs.sqlite")
    _distro.add_data_dir_arg(ap)
    args = ap.parse_args(argv)
    _distro.set_data_root(args.data_dir)

    if bool(args.dist) == bool(args.site):
        raise SystemExit("Укажите ровно один источник: --dist <дистрибутив> либо --site <каталог или zip>")

    if args.site:
        site = Path(args.site)
        if not site.exists():
            raise SystemExit(f"Зеркало сайта не найдено: {site}")
        out = Path(args.out) if args.out else _distro.data_root().parent / "script" / "docs.sqlite"
        sidebars = _parse_sidebars(args.sidebar) if args.sidebar else None
        pages, nodes = build_site(
            site,
            out,
            site_root=args.site_root,
            site_prefix=args.site_prefix,
            std_prefix=args.std_prefix,
            sidebars=sidebars,
            origin=args.origin,
        )
        print(f"Документация сайта: {pages} страниц, {nodes} узлов дерева -> {out}")
        return 0

    dist = Path(args.dist)
    if not dist.is_dir():
        raise SystemExit(f"Каталог дистрибутива не найден: {dist}")
    version = _distro.detect_version(dist, args.element_version)
    out = Path(args.out) if args.out else _distro.version_dir(version) / "docs.sqlite"
    pages, nodes = build(dist, out)
    if not args.out:
        _distro.update_index(version, make_default=not args.no_default)
    print(f"Документация {version}: {pages} страниц, {nodes} узлов дерева -> {out}")
    return 0


main = _distro.packed_step(main)


if __name__ == "__main__":
    raise SystemExit(main())
