"""MCP parameter aliases for docs_symbol, type_members and lint_source."""

from __future__ import annotations

import importlib
import sys
import types

import pytest

from xbsl import dataset, docs, i18n, mcpcli


class _FakeMCP:
    def __init__(self, name: str, version: str | None = None):
        self.name = name
        self.version = version
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn

        return deco

    def run(self):  # pragma: no cover
        pass


@pytest.fixture()
def stub_mcp(monkeypatch):
    """Import xbsl.mcp_server against a stub server so tests run without the mcp extra."""
    fast = types.ModuleType("mcp.server.fastmcp")
    fast.FastMCP = _FakeMCP
    monkeypatch.setitem(sys.modules, "mcp", types.ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "mcp.server", types.ModuleType("mcp.server"))
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fast)
    sys.modules.pop("xbsl.mcp_server", None)
    module = importlib.import_module("xbsl.mcp_server")
    try:
        yield module
    finally:
        sys.modules.pop("xbsl.mcp_server", None)


@pytest.fixture()
def stub_docs(monkeypatch):
    """Synthetic documentation lookup for docs_symbol tests without docs.sqlite."""
    pages = {
        "Array": {
            "id": "types/array",
            "title": "Array",
            "kind": "type",
            "html": "<p>Ordered list of values.</p>",
        },
    }

    def fake_for_symbol(name: str, corpus: str = docs.CORPUS_ELEMENT):
        return pages[name]["id"] if name in pages else None

    def fake_page(doc_id: str, corpus: str = docs.CORPUS_ELEMENT):
        for record in pages.values():
            if record["id"] == doc_id:
                return dict(record)
        return None

    monkeypatch.setattr(docs, "for_symbol", fake_for_symbol)
    monkeypatch.setattr(docs, "page", fake_page)
    monkeypatch.setattr(docs, "member_doc", lambda name, corpus=docs.CORPUS_ELEMENT: None)


@pytest.fixture()
def stub_stdlib(monkeypatch):
    """Synthetic stdlib catalog for type_members tests without platform data."""
    catalog = {
        "type_members": {
            "Array": {"properties": ["Count"], "methods": ["Add"]},
        },
        "member_types": {
            "Array": {"Add": None},
        },
        "facet_members": {},
    }
    monkeypatch.setattr(dataset, "load_json", lambda name: catalog)


# --- docs_symbol -------------------------------------------------------------------------


def test_docs_symbol_accepts_canonical_name_and_symbol_alias(stub_mcp, stub_docs):
    canonical_pos = stub_mcp.docs_symbol("Array")
    canonical_kw = stub_mcp.docs_symbol(name="Array")
    via_alias = stub_mcp.docs_symbol(symbol="Array")
    same_both = stub_mcp.docs_symbol(name="Array", symbol="Array")

    assert canonical_pos["id"] == "types/array"
    assert canonical_kw == canonical_pos
    assert via_alias == canonical_pos
    assert same_both == canonical_pos


def test_docs_symbol_rejects_conflict_between_name_and_symbol(stub_mcp, stub_docs):
    answer = stub_mcp.docs_symbol(name="Array", symbol="String")

    assert "error" in answer
    assert "name" in answer["error"] and "symbol" in answer["error"]


@pytest.mark.parametrize("kwargs", [{}, {"name": ""}, {"symbol": "   "}])
def test_docs_symbol_rejects_missing_or_blank_name(stub_mcp, stub_docs, kwargs):
    answer = stub_mcp.docs_symbol(**kwargs)

    assert "error" in answer
    assert "name" in answer["error"] and "symbol" in answer["error"]


# --- type_members ------------------------------------------------------------------------


def test_type_members_accepts_canonical_name_and_aliases(stub_mcp, stub_stdlib):
    canonical_pos = stub_mcp.type_members("Array")
    canonical_kw = stub_mcp.type_members(name="Array")
    via_type = stub_mcp.type_members(type="Array")
    via_type_name = stub_mcp.type_members(type_name="Array")
    same_all = stub_mcp.type_members(name="Array", type="Array", type_name="Array")

    assert canonical_pos == {"type": "Array", "properties": ["Count"], "methods": {"Add": None}}
    assert canonical_kw == canonical_pos
    assert via_type == canonical_pos
    assert via_type_name == canonical_pos
    assert same_all == canonical_pos


@pytest.mark.parametrize("kwargs, pair", [
    ({"name": "Array", "type": "String"}, ("name", "type")),
    ({"name": "Array", "type_name": "String"}, ("name", "type_name")),
    ({"type": "Array", "type_name": "String"}, ("type", "type_name")),
    ({"name": "Array", "type": "Array", "type_name": "String"}, ("name", "type_name")),
])
def test_type_members_rejects_conflicting_aliases(stub_mcp, stub_stdlib, kwargs, pair):
    answer = stub_mcp.type_members(**kwargs)

    assert "error" in answer
    assert pair[0] in answer["error"] and pair[1] in answer["error"]


@pytest.mark.parametrize("kwargs", [{}, {"name": ""}, {"type": "  "}, {"type_name": ""}])
def test_type_members_rejects_missing_or_blank_name(stub_mcp, stub_stdlib, kwargs):
    answer = stub_mcp.type_members(**kwargs)

    assert "error" in answer
    assert "name" in answer["error"]
    assert "type" in answer["error"] and "type_name" in answer["error"]


# --- lint_source -------------------------------------------------------------------------


def test_lint_source_accepts_canonical_filename_and_path_alias(stub_mcp):
    source = "line with trailing spaces  \n"
    canonical_pos = stub_mcp.lint_source("Sample.xbsl", source, select=["whitespace/trailing"])
    canonical_kw = stub_mcp.lint_source(
        filename="Sample.xbsl", content=source, select=["whitespace/trailing"],
    )
    via_path = stub_mcp.lint_source(
        path="Sample.xbsl", content=source, select=["whitespace/trailing"],
    )
    same_both = stub_mcp.lint_source(
        filename="Sample.xbsl", path="Sample.xbsl", content=source, select=["whitespace/trailing"],
    )

    assert canonical_pos["summary"]["diagnostics"] == 1
    assert canonical_kw["diagnostics"] == canonical_pos["diagnostics"]
    assert via_path["diagnostics"] == canonical_pos["diagnostics"]
    assert same_both["diagnostics"] == canonical_pos["diagnostics"]


def test_lint_source_allows_empty_content_string(stub_mcp):
    answer = stub_mcp.lint_source(path="Empty.xbsl", content="", select=["whitespace/trailing"])

    assert "error" not in answer
    assert answer["summary"]["diagnostics"] == 0


def test_lint_source_rejects_conflict_between_filename_and_path(stub_mcp):
    answer = stub_mcp.lint_source(filename="A.xbsl", path="B.xbsl", content="")

    assert "error" in answer
    assert "filename" in answer["error"] and "path" in answer["error"]


@pytest.mark.parametrize("kwargs", [
    {"content": "text"},
    {"filename": "", "content": "text"},
    {"path": "   ", "content": "text"},
    {},
])
def test_lint_source_rejects_missing_or_blank_filename(stub_mcp, kwargs):
    answer = stub_mcp.lint_source(**kwargs)

    assert "error" in answer
    assert "filename" in answer["error"] and "path" in answer["error"]


def test_lint_source_rejects_missing_content(stub_mcp):
    answer = stub_mcp.lint_source(path="Sample.xbsl")

    assert "error" in answer
    assert "content" in answer["error"]


def test_mcpcli_lint_source_supports_path_alias_and_skips_conflicts():
    via_path = mcpcli.same_call("lint_source", {"path": "Sample.xbsl", "content": "x"})
    same_both = mcpcli.same_call(
        "lint_source", {"filename": "Sample.xbsl", "path": "Sample.xbsl", "content": "x"},
    )
    conflict = mcpcli.same_call(
        "lint_source", {"filename": "A.xbsl", "path": "B.xbsl", "content": "x"},
    )

    assert via_path is not None and "--filename" in via_path["cli"]
    assert same_both is not None and same_both["cli"] == via_path["cli"]
    assert conflict is None


# --- i18n and real FastMCP schema / validation -------------------------------------------


def test_alias_validation_errors_follow_selected_language(stub_mcp):
    i18n.set_lang("en")
    en_missing = stub_mcp.docs_symbol()["error"]
    en_conflict = stub_mcp.docs_symbol(name="Array", symbol="String")["error"]
    en_content = stub_mcp.lint_source(filename="Sample.xbsl")["error"]
    i18n.set_lang("ru")
    ru_missing = stub_mcp.docs_symbol()["error"]
    ru_conflict = stub_mcp.docs_symbol(name="Array", symbol="String")["error"]
    ru_content = stub_mcp.lint_source(filename="Sample.xbsl")["error"]

    for text in (en_missing, en_conflict, en_content):
        assert not any("а" <= ch <= "я" for ch in text.casefold())
    for text in (ru_missing, ru_conflict, ru_content):
        assert any("а" <= ch <= "я" for ch in text.casefold())


def test_fastmcp_schemas_expose_aliases_and_still_forbid_unknown_arguments():
    """The real MCP server schema accepts each alias and still rejects unknown names."""
    try:
        importlib.import_module("mcp.server.mcpserver")
    except ImportError:
        pytest.importorskip("mcp.server.fastmcp")
    validation_error = pytest.importorskip("pydantic").ValidationError

    sys.modules.pop("xbsl.mcp_server", None)
    try:
        module = importlib.import_module("xbsl.mcp_server")
        tools = {t.name: t for t in module.mcp._tool_manager.list_tools()}

        docs_props = tools["docs_symbol"].parameters["properties"]
        assert {"name", "symbol"} <= set(docs_props)
        docs_model = tools["docs_symbol"].fn_metadata.arg_model
        assert docs_model.model_validate({"symbol": "Array"})
        assert docs_model.model_validate({"name": "Array"})
        with pytest.raises(validation_error):
            docs_model.model_validate({"unknown_arg": "Array"})

        type_props = tools["type_members"].parameters["properties"]
        assert {"name", "type", "type_name"} <= set(type_props)
        type_model = tools["type_members"].fn_metadata.arg_model
        assert type_model.model_validate({"type": "Array"})
        assert type_model.model_validate({"type_name": "Array"})
        assert type_model.model_validate({"name": "Array"})
        with pytest.raises(validation_error):
            type_model.model_validate({"unknown_arg": "Array"})

        lint_props = tools["lint_source"].parameters["properties"]
        assert {"filename", "path", "content"} <= set(lint_props)
        lint_model = tools["lint_source"].fn_metadata.arg_model
        assert lint_model.model_validate({"path": "Sample.xbsl", "content": ""})
        assert lint_model.model_validate({"filename": "Sample.xbsl", "content": ""})
        with pytest.raises(validation_error):
            lint_model.model_validate({"path": "Sample.xbsl", "content": "", "rules": []})
    finally:
        sys.modules.pop("xbsl.mcp_server", None)
