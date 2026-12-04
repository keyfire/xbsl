"""Page and sidebar parsing in xbsl/extract/docs.py - on mini fixtures (no distribution)."""

from xbsl.extract import _distro
from xbsl.extract import docs as ex

ORIGIN = "https://1cmycloud.com"

# A mini page in Docusaurus markup: breadcrumbs and footer outside the content block, a link to Std,
# a hash anchor, a Prism code block, an image, and a control character inside a word.
PAGE = (
    "<html><body><article>"
    '<nav class="theme-doc-breadcrumbs"><span itemprop="name">Мас\x00сив</span></nav>'
    '<div class="theme-doc-markdown markdown"><div class="row"><div class="col col--12 markdown">'
    "<header><h1>Мас\x00сив</h1></header>"
    "<p><code>Стд::Коллекции::Массив</code>  <code>Доступность: КлиентИСервер</code></p>"
    '<p>См. <a href="/docs/help/stdlib/element/xbsl/Std/Object_ru/">Объект</a> и '
    '<a href="https://example.org/x">внешнее</a>.</p>'
    '<h2 class="anchor anchorWithStickyNavbar" id="r">Раздел'
    '<a href="#r" class="hash-link" title="ссылка">​</a></h2>'
    '<div class="language-xbsl codeBlockContainer"><div class="codeBlockContent">'
    '<pre class="prism-code"><code class="codeBlockLines">'
    '<span class="token-line"><span class="token xbsl-keyword">знч</span>'
    '<span class="token plain"> Х = 1</span><br></span>'
    '<span class="token-line"><span class="token plain">  Х = 2</span><br></span></code></pre></div></div>'
    '<p><img decoding="async" alt="s" src="/docs/help/assets/images/a.png" width="10" class="img_x"></p>'
    "</div></div></div>"
    '<footer class="theme-doc-footer">низ страницы</footer>'
    "</article></body></html>"
)

ENTRY = "data/docs/help/ru/stdlib/element/xbsl/Std/Collections/Array_ru/index.html"


def _rec():
    return ex._record(ENTRY, PAGE, ORIGIN)


def test_fields_extracted():
    r = _rec()
    assert r["id"] == "stdlib/element/xbsl/Std/Collections/Array_ru"  # id = URL path without /docs/help/
    assert r["title"] == "Массив"                                     # the control character is cleaned out
    assert r["qualified"] == "Стд::Коллекции::Массив"
    assert r["availability"] == "КлиентИСервер"
    assert r["url"] == ORIGIN + "/docs/help/stdlib/element/xbsl/Std/Collections/Array_ru/"


def test_topic_does_not_borrow_a_qualifier():
    # On a guide topic the same `Стд::...` pattern matches a name QUOTED in its prose; stored
    # as the page's own qualifier it would then answer symbol lookups for that name.
    topic = ex._record("data/docs/help/ru/topics/set-method-breakpoint/index.html", PAGE, ORIGIN)
    assert topic["id"] == "topics/set-method-breakpoint"
    assert topic["qualified"] == ""


def test_kind_heuristic():
    assert ex._kind("... Иерархия типа ...") == "type"
    assert ex._kind("... Места применения ...") == "annotation"
    assert ex._kind("... Синтаксис ... Параметры ...") == "method"
    assert ex._kind("просто текст") == "member"


def test_chrome_stripped():
    html = _rec()["html"]
    assert "theme-doc" not in html and "breadcrumbs" not in html
    assert "низ страницы" not in html       # the footer is outside the content
    assert "class=" not in html and "<nav" not in html and "<div" not in html
    assert "hash-link" not in html and "​" not in html


def test_internal_link_rewritten_external_kept():
    html = _rec()["html"]
    assert '<a href="#stdlib/element/xbsl/Std/Object_ru">Объект</a>' in html
    assert '<a href="https://example.org/x">внешнее</a>' in html


def test_code_flattened():
    html = _rec()["html"]
    # line breaks and indentation inside a code block survive (not eaten by whitespace normalization)
    assert "<pre><code>знч Х = 1\n  Х = 2</code></pre>" in html
    assert "token" not in html and "<span" not in html


def test_image_preserved_and_ref_collected():
    html = _rec()["html"]
    assert '<img src="assets/images/a.png">' in html
    assert ex._ASSET_REF_RE.findall(html) == ["assets/images/a.png"]


def test_text_has_no_tags():
    text = _rec()["text"]
    assert "<" not in text and ">" not in text
    assert "Массив" in text and "знч Х = 1" in text


def _cards_html(body: str) -> str:
    """The cleaned html of a content block that holds `body`."""
    return ex._clean(f'<article><div class="theme-doc-markdown markdown">{body}</div></article>')[0]


LINK_CARDS = (
    '<h3 id="d">Данные</h3><div class="docs-cards">'
    '<div class="docs-card"><a class="docs-card__wrapping-link" href="/docs/help/topics/tasks/">'
    '<div class="docs-card__container"><div class="docs-card__icon-container">'
    '<img src="/docs/help/img/gray/Catalog_gray.svg" class="docs-card__icon" /></div>'
    '<div class="docs-card__header">Задачи</div></div></a></div>'
    '<div class="docs-card"><a class="docs-card__wrapping-link" href="/docs/help/topics/steps/">'
    '<div class="docs-card__container"><div class="docs-card__header">Шаги</div>'
    "<p>Шаги задачи по порядку</div></a></div></div>"
)


def test_link_cards_become_a_list():
    # Unwrapped, the cards of a grid ran together into one word ("ЗадачиШаги").
    html = _cards_html(LINK_CARDS)
    assert (
        '<ul><li><a href="#topics/tasks">Задачи</a></li>'
        '<li><a href="#topics/steps">Шаги</a> – Шаги задачи по порядку</li></ul>'
    ) in html
    assert "ЗадачиШаги" not in html and "<img" not in html


def test_code_fragment_of_a_link_card_stays_code():
    # The lines of a fragment are divs with a left padding of 20px a step; flattened, they ran into
    # the description of the card.
    body = (
        '<div class="docs-cards cards-with-code"><div class="docs-card">'
        '<a class="docs-card__wrapping-link" href="/docs/help/topics/tasks/"><div class="docs-card__container">'
        '<div class="docs-card__header">Задачи</div><div class="docs-card__code-fragment">'
        '<div class="docs-card__code-fragment-vertical-line docs-card__code-fragment-vertical-line_orange"></div>'
        '<div class="docs-card__code-fragment-content">'
        '<div class="docs-card__code-fragment-line" style="padding-left:0px">если Готово</div>'
        '<div class="docs-card__code-fragment-line" style="padding-left:20px">Закрыть()</div>'
        '</div></div><p>Как закрыть задачу</div></a></div></div>'
    )
    html = _cards_html(body)
    assert (
        '<ul><li><a href="#topics/tasks">Задачи</a> – Как закрыть задачу'
        "<pre><code>если Готово\n    Закрыть()</code></pre></li></ul>"
    ) in html


def test_example_cards_keep_the_verdict():
    # The only mark of a right or a wrong example is its icon, an image the extraction drops.
    body = (
        '<div class="docs-cards"><div class="docs-card"><div class="docs-card__container">'
        '<div class="docs-card__icon-container"><img src="/docs/help/img/correct-32.svg" '
        'class="docs-card__icon" /></div><pre class="prism-code"><code>А = 1</code></pre></div></div>'
        '<div class="docs-card"><div class="docs-card__container">'
        '<div class="docs-card__icon-container"><img src="/docs/help/img/incorrect-32.svg" '
        'class="docs-card__icon" /></div><pre class="prism-code"><code>А = 2</code></pre></div></div></div>'
    )
    html = _cards_html(body)
    assert html.index("<strong>Правильно:</strong>") < html.index("А = 1")
    assert html.index("А = 1") < html.index("<strong>Неправильно:</strong>") < html.index("А = 2")


def test_card_header_stays_apart_from_its_text():
    body = (
        '<div class="docs-cards"><div class="docs-card"><div class="docs-card__container">'
        '<div class="docs-card__header">Заголовок</div><p>Текст карточки</div></div></div>'
    )
    html = _cards_html(body)
    assert "<p><strong>Заголовок</strong></p>" in html
    assert "ЗаголовокТекст" not in ex._clean(
        f'<article><div class="theme-doc-markdown markdown">{body}</div></article>')[1]


def test_no_content_block_returns_none():
    assert ex._record("x/index.html", "<html><body>нет разметки</body></html>", ORIGIN) is None


# The same page as a minified docs site writes it: a value without spaces goes unquoted
# (`class=hash-link`, `href=/docs/help/...`, `id=r`).
PAGE_MINIFIED = (
    "<html><body><article>"
    "<nav class=theme-doc-breadcrumbs><span itemprop=name>Мас\x00сив</span></nav>"
    '<div class="theme-doc-markdown markdown"><div class=row><div class="col col--12 markdown">'
    "<header><h1>Мас\x00сив</h1></header>"
    "<p><code>Стд::Коллекции::Массив</code>  <code>Доступность: КлиентИСервер</code></p>"
    "<p>См. <a href=/docs/help/stdlib/element/xbsl/Std/Object_ru/>Объект</a> и "
    "<a href=https://example.org/x>внешнее</a>.</p>"
    '<h2 class="anchor anchorTargetStickyNavbar" id=r>Раздел'
    "<a href=#r class=hash-link title=ссылка translate=no>​</a></h2>"
    '<div class="language-xbsl codeBlockContainer"><div class=codeBlockContent>'
    "<pre class=prism-code><code class=codeBlockLines>"
    '<span class=token-line><span class="token xbsl-keyword">знч</span>'
    '<span class="token plain"> Х = 1</span><br></span>'
    '<span class=token-line><span class="token plain">  Х = 2</span><br></span></code></pre></div></div>'
    "<p><img decoding=async alt=s src=/docs/help/assets/images/a.png width=10 class=img_x></p>"
    "</div></div></div>"
    "<footer class=theme-doc-footer>низ страницы</footer>"
    "</article></body></html>"
)


def test_minified_page_reads_as_the_quoted_one():
    assert ex._record(ENTRY, PAGE_MINIFIED, ORIGIN) == _rec()


def test_normalize_markup_keeps_quoted_values_whole():
    # `url=` inside a quoted value is not an attribute; `>` inside quotes does not end the tag
    assert (_distro.normalize_markup('<meta http-equiv=refresh content="0; url=/docs/help/x/">')
            == '<meta http-equiv="refresh" content="0; url=/docs/help/x/">')
    assert _distro.normalize_markup("<div data-x='a>b' id=y>т=1</div>") == "<div data-x='a>b' id=\"y\">т=1</div>"
    assert _distro.normalize_markup(PAGE) == PAGE


def test_normalize_markup_escapes_a_bare_angle_bracket_in_text():
    # a minified page writes `>` in text as it is; a script keeps its own
    assert (_distro.normalize_markup("<p><code>Стд::Коллекции::Массив&lt;ТипЭлемента></code></p>")
            == "<p><code>Стд::Коллекции::Массив&lt;ТипЭлемента&gt;</code></p>")
    script = "<script>if(a>b){x='<a href=y>'}</script><!-- a>b -->"
    assert _distro.normalize_markup(script) == script


# --- sidebar parsing ------------------------------------------------------------------

# A mini bundle: two sidebars; the second has a label with extra quote escaping (as in the real
# bundle, 'Ключевое слово \\"ничто\\"') that plain json.loads cannot handle.
JS = (
    'x={"developer":[{"type":"category","label":"Основы","items":['
    '{"type":"link","label":"Обзор","href":"/docs/help/topics/overview"}]},'
    '{"type":"link","label":"Тип","href":"/docs/help/stdlib/element/xbsl/Std/String_ru"}],'
    '"xbslStdlib":[{"type":"link","label":"Ключевое слово \\\\"ничто\\\\"",'
    '"href":"/docs/help/topics/void"}]}'
)


def test_sidebar_items_parsed():
    dev = ex._sidebar_items(JS, "developer")
    assert dev is not None and len(dev) == 2
    assert dev[0]["label"] == "Основы" and dev[0]["items"][0]["href"].endswith("/overview")


def test_sidebar_double_escaped_quote_repaired():
    std = ex._sidebar_items(JS, "xbslStdlib")   # contains the label with \\"ничто\\"
    assert std is not None and len(std) == 1
    assert "ничто" in std[0]["label"]


def test_sidebar_javascript_escapes_repaired():
    # a newer bundle writes a guillemet as `\xab` and a quote as `\'` - not JSON escapes
    js = ('x={"developer":[{"type":"link","href":"/docs/help/topics/overview",'
          '"label":"\\xab1\\u0421:\\u042d\\u043b\\u0435\\u043c\\u0435\\u043d\\u0442\\xbb, \\\\x \\\'ok\\\'"}]}')
    dev = ex._sidebar_items(js, "developer")
    assert dev is not None and dev[0]["label"] == "\u00ab1С:Элемент\u00bb, \\x 'ok'"


def test_collect_hrefs_skips_template_ns():
    items = [
        {"type": "link", "label": "ok", "href": "/docs/help/topics/x"},
        {"type": "category", "label": "tpl",
         "href": "/docs/help/stdlib/element/xbsl/DeveloperName/P/S",
         "items": [{"type": "link", "label": "y", "href": "/docs/help/stdlib/element/xbsl/DeveloperName/P/S/y"}]},
    ]
    out: set[str] = set()
    ex._collect_hrefs(items, out)
    assert out == {"topics/x"}                  # the template namespace and its subtree are skipped


def test_href_to_page():
    assert ex._href_to_page("/docs/help/topics/x") == "topics/x"
    assert ex._href_to_page("https://external/x") is None
    assert ex._href_to_page("") is None


# --- the whole build over a mini distribution ------------------------------------------

def _page(title: str, body: str = "") -> str:
    return (f'<article><div class="theme-doc-markdown markdown"><header><h1>{title}</h1></header>'
            f"{body}</div></article>")


def test_build_takes_the_property_reference_panels(tmp_path):
    """The property references are panels of their own; their pages and sections land in the base.

    A panel the bundle lacks (an older distribution) yields no section, and the order of the
    sections is that of SIDEBARS - the order of the site menu.
    """
    import sqlite3
    import zipfile

    prop = "stdlib/element/ProjectElements/Std/Enums/EventImportance_ru"
    js = (
        'x={"developer":[{"type":"link","label":"Обзор","href":"/docs/help/topics/overview"}],'
        '"projectElementsStdlib":[{"type":"category","label":"Перечисления",'
        '"href":"/docs/help/stdlib/element/ProjectElements/Std/Enums/","items":['
        f'{{"type":"link","label":"ВажностьСобытия","href":"/docs/help/{prop}"}}]}}]}}'
    )
    dist = tmp_path / "dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / "element-server-with-ide-1.0.0-x.car", "w") as car:
        car.writestr(ex.SITE_ROOT + "assets/js/sidebars.js", js)
        car.writestr(ex.SITE_ROOT + "topics/overview/index.html", _page("Обзор"))
        car.writestr(ex.SITE_ROOT + "stdlib/element/ProjectElements/Std/Enums/index.html",
                     _page("Перечисления"))
        car.writestr(ex.SITE_ROOT + prop + "/index.html", _page(
            "ВажностьСобытия", '<h2 id="литералы">Литералы</h2><h4 id="изконструктора">ИзКонструктора</h4>'))
    out = tmp_path / "data" / "docs.sqlite"
    out.parent.mkdir()
    pages, _nodes = ex.build(dist, out)
    assert pages == 3
    con = sqlite3.connect(out)
    try:
        assert con.execute("SELECT title FROM pages WHERE id = ?", (prop,)).fetchone() == ("ВажностьСобытия",)
        sections = [row[0] for row in con.execute("SELECT label FROM tree WHERE parent IS NULL ORDER BY ord")]
        link = con.execute("SELECT kind FROM tree WHERE page = ? AND anchor IS NULL", (prop,)).fetchone()
    finally:
        con.close()
    assert sections == ["Руководство разработчика", "Свойства элементов проекта"]
    assert link == ("link",)
    assert [label for key, label in ex.SIDEBARS if key.endswith("Stdlib")] == [
        "Типы языка 1С:Элемент", "Свойства элементов проекта", "Свойства компонентов интерфейса",
        "Схема процесса интеграции", "Язык запросов",
    ]


def _glossary_dist(tmp_path):
    """A distribution whose overview links to a glossary term, the term under the glossary panel."""
    import zipfile

    term = "topics/terms/tenant"
    js = (
        'x={"developer":[{"type":"link","label":"Обзор","href":"/docs/help/topics/overview"}],'
        '"glossary":[{"type":"category","label":"А","items":['
        f'{{"type":"link","label":"Абонент","href":"/docs/help/{term}"}}]}}]}}'
    )
    dist = tmp_path / "dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / "element-server-with-ide-1.0.0-x.car", "w") as car:
        car.writestr(ex.SITE_ROOT + "assets/js/sidebars.js", js)
        car.writestr(ex.SITE_ROOT + "topics/overview/index.html",
                     _page("Обзор", f'<p><a href="/docs/help/{term}">Абонент</a></p>'))
        car.writestr(ex.SITE_ROOT + term + "/index.html",
                     _page("Абонент", "<p>Клиент сервиса.</p>"))
    return dist, term


def _built(tmp_path, dist) -> tuple[list[str], list[str]]:
    """(page ids, section labels) of a database built from the distribution."""
    import sqlite3

    out = tmp_path / "data" / "docs.sqlite"
    out.parent.mkdir(exist_ok=True)
    ex.build(dist, out)
    con = sqlite3.connect(out)
    try:
        ids = [row[0] for row in con.execute("SELECT id FROM pages ORDER BY id")]
        roots = con.execute("SELECT label FROM tree WHERE parent IS NULL ORDER BY ord")
        sections = [row[0] for row in roots]
    finally:
        con.close()
    return ids, sections


def test_build_takes_the_glossary_panel(tmp_path, monkeypatch):
    """The pages of the property references link to the terms of the glossary, a panel of its
    own; without the panel those links led nowhere. It stands last, as in the site menu.

    The control builds the same distribution without the panel: the term is not taken, so it is
    the panel that brings it.
    """
    dist, term = _glossary_dist(tmp_path)

    ids, sections = _built(tmp_path, dist)
    assert term in ids
    assert sections == ["Руководство разработчика", "Глоссарий"]
    assert ex.SIDEBARS[-1] == ("glossary", "Глоссарий")

    monkeypatch.setattr(ex, "SIDEBARS", [pair for pair in ex.SIDEBARS if pair[0] != "glossary"])
    ids, sections = _built(tmp_path, dist)
    assert term not in ids
    assert sections == ["Руководство разработчика"]


def _script_mirror_files() -> dict[str, bytes]:
    """Synthetic Docusaurus mirror with a custom URL prefix (/console/help/lang/docs/)."""
    prefix = ex.SCRIPT_SITE_PREFIX
    js = (
        'x={"developer":[{"type":"link","label":"Обзор языка",'
        f'"href":"{prefix}topics/overview"}}],'
        '"stdlibScript":[{"type":"link","label":"КлиентHttp",'
        f'"href":"{prefix}stdlib/Std/Http/HttpClient_ru"}}]}}'
    )
    overview = _page(
        "Обзор языка",
        f'<p>См. <a href="{prefix}stdlib/Std/Http/HttpClient_ru/">КлиентHttp</a>.</p>'
        f'<p><img src="{prefix}assets/images/scheme.png" alt="s"></p>',
    )
    http_client = _page(
        "КлиентHttp",
        "<p><code>Стд::Http::КлиентHttp</code></p>"
        '<h2 id="иерархия-типа">Иерархия типа</h2><p>Клиент запросов.</p>',
    )
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<urlset><url><loc>{prefix}topics/overview/</loc></url></urlset>"
    )
    return {
        "assets/js/sidebar.js": js.encode("utf-8"),
        "topics/overview/index.html": overview.encode("utf-8"),
        "stdlib/Std/Http/HttpClient_ru/index.html": http_client.encode("utf-8"),
        "assets/images/scheme.png": b"\x89PNG\r\n\x1a\n",
        "sitemap.xml": sitemap.encode("utf-8"),
    }


def test_build_site_from_directory_and_zip_mirror(tmp_path):
    """Generic Docusaurus extraction handles directory and nested zip mirrors with custom prefixes."""
    import sqlite3
    import zipfile

    files = _script_mirror_files()
    mirror_dir = tmp_path / "mirror_dir" / "host" / "console" / "help" / "lang" / "docs"
    for rel, data in files.items():
        target = mirror_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    out_dir_db = tmp_path / "out_dir" / "docs.sqlite"
    pages, nodes = ex.build_site(tmp_path / "mirror_dir", out_dir_db)
    assert pages == 2 and nodes > 0
    assert (out_dir_db.parent / "assets" / "images" / "scheme.png").is_file()

    con = sqlite3.connect(out_dir_db)
    try:
        rows = {
            row[0]: row for row in con.execute(
                "SELECT id, kind, title, qualified, url, html FROM pages"
            )
        }
        sections = [row[0] for row in con.execute("SELECT label FROM tree WHERE parent IS NULL ORDER BY ord")]
    finally:
        con.close()

    assert set(rows) == {"topics/overview", "stdlib/Std/Http/HttpClient_ru"}
    assert rows["stdlib/Std/Http/HttpClient_ru"][1] == "type"
    assert rows["stdlib/Std/Http/HttpClient_ru"][3] == "Стд::Http::КлиентHttp"
    assert rows["topics/overview"][4] == "https://1cmycloud.com/console/help/lang/docs/topics/overview/"
    assert '<a href="#stdlib/Std/Http/HttpClient_ru">КлиентHttp</a>' in rows["topics/overview"][5]
    assert '<img src="assets/images/scheme.png">' in rows["topics/overview"][5]
    assert sections == ["Язык 1С:Элемент", "Типы языка 1С:Элемент.Скрипт"]

    mirror_zip = tmp_path / "mirror.zip"
    with zipfile.ZipFile(mirror_zip, "w") as zf:
        for rel, data in files.items():
            zf.writestr("site/console/help/lang/docs/" + rel, data)

    out_zip_db = tmp_path / "out_zip" / "docs.sqlite"
    assert ex.main(["--site", str(mirror_zip), "--out", str(out_zip_db)]) == 0
    assert out_zip_db.is_file()
