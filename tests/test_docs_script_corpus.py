"""Multi-corpus documentation access (1C:Element + 1C:Element.Script) on synthetic fixtures."""

import sqlite3
from pathlib import Path

import pytest

from xbsl import dataset, docs
from xbsl.extract import docs as ex


def _has_fts5() -> bool:
    try:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False


pytestmark = pytest.mark.skipif(not _has_fts5(), reason="SQLite FTS5 is unavailable")

_VER = "9.9.9+0"
_ELEM_ARRAY = "stdlib/element/xbsl/Std/Collections/Array_ru"
_SCRIPT_ARRAY = "stdlib/Std/Collections/Array_ru"
_SCRIPT_SSH = "stdlib/Std/Ssh/SshConnection_ru"
_SHARED_TOPIC = "topics/basic-syntax"

_ELEM_PAGES = [
    (_ELEM_ARRAY, "type", "Массив", "Стд::Коллекции::Массив", "КлиентИСервер",
     f"https://1cmycloud.com/docs/help/{_ELEM_ARRAY}/",
     "<h1>Массив</h1><p>Платформенный массив значений.</p>"
     "<h2>Методы</h2><h3 id=\"добавить\">Добавить</h3><p>Добавляет элемент.</p>",
     "Массив Платформенный массив значений добавить элемент"),
    (_SHARED_TOPIC, "member", "Базовый синтаксис", "", "",
     f"https://1cmycloud.com/docs/help/{_SHARED_TOPIC}/",
     "<h1>Базовый синтаксис</h1><p>Синтаксис платформы 1С:Элемент.</p>",
     "Базовый синтаксис платформы 1С Элемент"),
]

_SCRIPT_PAGES = [
    (_SCRIPT_ARRAY, "type", "Массив", "Стд::Коллекции::Массив", "",
     f"https://1cmycloud.com/console/help/lang/docs/{_SCRIPT_ARRAY}/",
     "<h1>Массив</h1><p>Массив в автономном языке скриптов.</p>"
     "<h2>Методы</h2><h3 id=\"очистить\">Очистить</h3><p>Очищает массив скрипта.</p>",
     "Массив автономном языке скриптов очистить"),
    (_SCRIPT_SSH, "type", "СоединениеSsh", "Стд::Ssh::СоединениеSsh", "",
     f"https://1cmycloud.com/console/help/lang/docs/{_SCRIPT_SSH}/",
     '<h1>СоединениеSsh</h1><p>Клиент SSH для выполнения команд. <img src="assets/s.png"></p>'
     "<h2>Методы</h2><h3 id=\"выполнить-команду\">ВыполнитьКоманду</h3>"
     "<p>ВыполнитьКоманду(Команда: Строка): Строка</p>",
     "СоединениеSsh Клиент SSH выполнения команд выполнить команду"),
    (_SHARED_TOPIC, "member", "Базовый синтаксис", "", "",
     f"https://1cmycloud.com/console/help/lang/docs/{_SHARED_TOPIC}/",
     "<h1>Базовый синтаксис</h1><p>Синтаксис 1С:Элемент.Скрипт.</p>",
     "Базовый синтаксис 1С Элемент Скрипт"),
]

_ELEM_TREE = [
    (1, None, 0, "Типы 1С:Элемент", None, None, "section"),
    (2, 1, 0, "Массив", _ELEM_ARRAY, None, "link"),
]

_SCRIPT_TREE = [
    (1, None, 0, "Язык 1С:Элемент", None, None, "section"),
    (2, 1, 0, "СоединениеSsh", _SCRIPT_SSH, None, "link"),
]


def _write_db(db_path: Path, pages, tree=()) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(ex._SCHEMA)
    for page in pages:
        con.execute("INSERT INTO pages VALUES(?,?,?,?,?,?,?)", page[:7])
        con.execute("INSERT INTO pages_fts(id,title,qualified,text) VALUES(?,?,?,?)",
                    (page[0], page[2], page[3], page[7]))
    con.executemany("INSERT INTO tree VALUES(?,?,?,?,?,?,?)", tree)
    con.commit()
    con.close()


@pytest.fixture
def dual_docs(tmp_path):
    elem_root = tmp_path / "data" / "element"
    script_root = tmp_path / "data" / "script"
    _write_db(elem_root / _VER / "docs.sqlite", _ELEM_PAGES, _ELEM_TREE)
    (elem_root / "index.json").write_text(
        '{"available": ["%s"], "default": "%s"}' % (_VER, _VER), encoding="utf-8"
    )
    _write_db(script_root / "docs.sqlite", _SCRIPT_PAGES, _SCRIPT_TREE)
    (script_root / "assets").mkdir()
    (script_root / "assets" / "s.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    dataset.set_data_root(elem_root)
    docs.set_script_docs_root(None)
    yield elem_root, script_root
    dataset.set_data_root(None)
    docs.set_script_docs_root(None)


def test_available_and_corpora_discovery(dual_docs, tmp_path):
    assert docs.available(corpus="element") is True
    assert docs.available(corpus="script") is True
    assert docs.available(corpus="all") is True
    assert docs.corpora() == ["element", "script"]

    docs.set_script_docs_root(tmp_path / "missing-script")
    assert docs.available(corpus="script") is False
    assert docs.available(corpus="all") is True
    assert docs.corpora() == ["element"]


def test_env_var_overrides_script_docs_root(dual_docs, tmp_path, monkeypatch):
    alt = tmp_path / "custom-script"
    _write_db(alt / "docs.sqlite", [_SCRIPT_PAGES[1]], _SCRIPT_TREE)
    monkeypatch.setenv("XBSL_SCRIPT_DOCS_DIR", str(alt))
    assert docs.script_docs_root() == alt
    assert docs.page(f"script:{_SCRIPT_SSH}")["title"] == "СоединениеSsh"
    assert docs.page(f"script:{_SCRIPT_ARRAY}") is None


def test_page_disambiguates_colliding_ids(dual_docs):
    elem_page = docs.page(_SHARED_TOPIC)
    assert elem_page["id"] == _SHARED_TOPIC
    assert "платформы" in elem_page["html"]
    assert "corpus" not in elem_page

    script_by_prefix = docs.page(f"script:{_SHARED_TOPIC}")
    assert script_by_prefix["id"] == f"script:{_SHARED_TOPIC}"
    assert script_by_prefix["corpus"] == "script"
    assert "Скрипт" in script_by_prefix["html"]

    script_by_param = docs.page(_SHARED_TOPIC, corpus="script")
    assert script_by_param == script_by_prefix

    script_even_with_element = docs.page(f"script:{_SHARED_TOPIC}", corpus="element")
    assert script_even_with_element == script_by_prefix


def test_search_across_corpora(dual_docs):
    elem_hits = docs.search("массив", corpus="element")
    assert [h["id"] for h in elem_hits] == [_ELEM_ARRAY]
    assert "corpus" not in elem_hits[0]

    script_hits = docs.search("массив", corpus="script")
    assert [h["id"] for h in script_hits] == [f"script:{_SCRIPT_ARRAY}"]
    assert script_hits[0]["corpus"] == "script"

    all_hits = docs.search("массив", corpus="all")
    assert {h["id"] for h in all_hits} == {_ELEM_ARRAY, f"script:{_SCRIPT_ARRAY}"}
    assert {h["corpus"] for h in all_hits} == {"element", "script"}

    ssh_only = docs.search("СоединениеSsh", corpus="all")
    assert [h["id"] for h in ssh_only] == [f"script:{_SCRIPT_SSH}"]
    assert ssh_only[0]["corpus"] == "script"


def test_symbol_and_member_lookup_in_script_corpus(dual_docs):
    assert docs.for_symbol("СоединениеSsh", corpus="element") is None
    assert docs.for_symbol("СоединениеSsh", corpus="script") == f"script:{_SCRIPT_SSH}"
    assert docs.for_symbol("СоединениеSsh", corpus="all") == f"script:{_SCRIPT_SSH}"

    found = docs.member_doc("ВыполнитьКоманду", corpus="script")
    assert found["member"] == "ВыполнитьКоманду"
    assert found["page"]["id"] == f"script:{_SCRIPT_SSH}"
    assert found["page"]["corpus"] == "script"

    found_all = docs.member_doc("ВыполнитьКоманду", corpus="all")
    assert found_all["page"]["id"] == f"script:{_SCRIPT_SSH}"


def test_tree_and_asset_for_script_corpus(dual_docs):
    script_tree = docs.tree(corpus="script")
    assert script_tree[0]["label"] == "Язык 1С:Элемент"
    assert script_tree[1]["page"] == f"script:{_SCRIPT_SSH}"

    merged_tree = docs.tree(corpus="all")
    assert len(merged_tree) == 4
    assert len({node["node"] for node in merged_tree}) == 4

    img = docs.asset("assets/s.png", corpus="script")
    assert img is not None and img["mime"] == "image/png"
    assert docs.asset("script:assets/s.png") is not None
    assert docs.asset("assets/../../secret.txt", corpus="script") is None


def test_unknown_corpus_rejected(dual_docs):
    with pytest.raises(ValueError):
        docs.search("массив", corpus="unknown")
    with pytest.raises(ValueError):
        docs.page(_SHARED_TOPIC, corpus="unknown")


def test_mcp_docs_tools_with_script_corpus(dual_docs, mcp_module):
    hits = mcp_module.docs_search("SSH", corpus="script")
    assert len(hits) == 1
    assert hits[0]["id"] == f"script:{_SCRIPT_SSH}"
    assert hits[0]["corpus"] == "script"

    # Passing the script:-prefixed id back to docs_page works without repeating corpus.
    article = mcp_module.docs_page(hits[0]["id"])
    assert article["id"] == f"script:{_SCRIPT_SSH}"
    assert article["corpus"] == "script"
    assert "Клиент SSH" in article["text"]

    brief = mcp_module.docs_page(_SHARED_TOPIC, brief=True, corpus="script")
    assert brief["corpus"] == "script"
    assert "Скрипт" in brief["summary"]

    sym = mcp_module.docs_symbol("СоединениеSsh", corpus="script", section="Methods")
    assert sym["corpus"] == "script"
    assert "ВыполнитьКоманду" in sym["text"]

    member = mcp_module.docs_symbol("ВыполнитьКоманду", corpus="all")
    assert member["corpus"] == "script"
    assert member["member"] == "ВыполнитьКоманду"

    assert "error" in mcp_module.docs_search("SSH", corpus="invalid")
    assert "error" in mcp_module.docs_page(_SHARED_TOPIC, corpus="invalid")
    assert "error" in mcp_module.docs_symbol("Массив", corpus="invalid")
