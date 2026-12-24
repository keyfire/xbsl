"""Shared test setup.

The language/type data (xbsl/data/element/...) is extracted from a 1C:Element distribution
and may not have been generated (e.g. in a public checkout without a data bundle). Tests that
need the data are skipped rather than failed: either a whole module (_DATA_DEPENDENT) or a single
test marked `@pytest.mark.needs_data` - the latter keeps the data-free tests of a mixed module
running in a public checkout.

The output language is pinned to Russian BEFORE EVERY TEST: assertions elsewhere match Russian
message text, and without pinning the result would depend on the developer's system locale. Once
at import is not enough - a test that runs cli.main without --lang unpins the language
(set_lang(None) restores the env/locale lookup), and every later test comparing Russian text then
fails on an English locale. The autouse fixture puts the pin back for each test; a test that needs
another language still sets it inside its own body.
"""

import importlib
import sys
import types

import pytest

from xbsl import dataset, freshness, i18n

i18n.set_lang("ru")


@pytest.fixture(autouse=True)
def _pinned_language(monkeypatch):
    # Pinned BOTH ways on purpose. set_lang covers the explicit selection; XBSL_LANG covers what
    # happens when a test runs cli.main without --lang: that call does set_lang(None), which drops
    # back to the env/locale lookup, and only the env keeps the fallback Russian. The i18n tests
    # that exercise env/locale override or delete this variable themselves.
    monkeypatch.setenv("XBSL_LANG", "ru")
    i18n.set_lang("ru")


@pytest.fixture(autouse=True)
def _private_mcp_journal(monkeypatch, tmp_path):
    # A test that starts or stops a server must not write into the developer's own MCP journal:
    # `xbsl mcp-log` would then report test processes as real server lives.
    monkeypatch.setenv("XBSL_MCP_JOURNAL", str(tmp_path / "mcp-journal.jsonl"))


@pytest.fixture(autouse=True)
def _no_data_read_yet(monkeypatch):
    # Every test stands for a process that has read no platform data yet. A long-lived server
    # compares the data files it READ with the disk (xbsl/freshness.py), and a file one test
    # read and then changed would count against every later test; nor does the start one test
    # takes arm the check for the next.
    dataset.forget_reads()
    freshness.take_noted()
    monkeypatch.setattr(freshness, "_data_watched", False)


_DATA_DEPENDENT = {
    "test_lexer",
    "test_language",
    "test_rule_binding_auto",  # the rule reads property unions from the ui schema
    "test_rule_list_navigation",  # the rule reads the list components from the ui schema
    "test_rule_yaml_doc_comments",  # the rule reads the metamodel and the ui schema
    "test_rule_comment_doc_marker",  # the rule parses the module
    "test_rule_comment_doc_tags",  # the rules parse the module
    "test_rule_ns_objects",
    "test_rules",
    "test_rule_environment",
    "test_rule_component_server",  # the rule tokenizes the module and reads terms
    "test_rule_global_unavailable",
    "test_rule_unknown_tabular_member",
    "test_rule_variable_names",  # code rules tokenize the module
    "test_rule_url_params",  # the rule tokenizes the module
    "test_rule_module_level",  # the rule parses the module
    "test_rule_param_redeclared",  # the same module: the rule parses the method bodies
    "test_style_rules",
    "test_rule_redundant_tostring",  # the rule tokenizes the module
    "test_mcp",
    "test_cli",
    "test_corpus",
    "test_rule_reserved",
    "test_index",
    "test_baseline",
    "test_unreadable_yaml",  # the rules read the stdlib catalog and the ui schema
    "test_rule_query_tables",
    "test_rule_query_in_composite",
    "test_rule_query_named_parameter",  # the rule tokenizes the module
    "test_rule_query_deletion_mark",  # the rule tokenizes the module
    "test_rule_row_fields",  # the rule parses the module
    "test_rule_unknown_attribute_property",  # the rule needs the metamodel
    "test_rule_item_id",  # the rule needs the metamodel
    "test_rule_deletion",  # the rule needs the metamodel (property default) and terms
    "test_rule_event_importance",  # the rule needs the metamodel (property default) and terms
    "test_rule_access_control",  # the rules read the platform names from terms
    "test_rule_localization",  # the rule reads the section names from the metamodel
    "test_rule_code_literal",  # the rule reads the platform message name from terms
    "test_rule_enum_values_bilingual",  # the rule needs the stdlib catalog and the term pairs
    "test_rule_property_since",  # the rule needs the ui schema
    "test_rule_form_scope",  # the rule needs the member catalogue and the term pairs
    "test_parser",  # the parser sits on the lexer, which sits on language.json
    "test_statement_no_effect",  # the rule parses code with the parser
    "test_return_mismatch",  # the rule parses code with the parser
    "test_catch_exceptions",  # the rule needs the stdlib catalog
    "test_rule_unclosed_resource",  # the rule parses the module and needs the stdlib catalog
    "test_rule_use_needs_closeable",  # the same pair: the parser and the type catalog
    "test_call_arity",  # the rule parses code with the parser
    "test_call_arity_cross",  # the rule needs the stdlib catalog
    "test_unknown_members",  # the rule needs the stdlib catalog
    "test_rule_resources",  # the rule tokenizes the module
    "test_rule_presentation_field",  # the rule needs the metamodel
    "test_rule_static_context",  # the rules parse and tokenize the module
    "test_rule_bound_property",  # the rule tokenizes the module
    "test_rule_computed_binding_assigned",  # the mapper tokenizes the module
    "test_rule_type_defaults",  # the rules tokenize the module (the catalog is pinned there)
    "test_translate",  # the translator reads the term pairs, the metamodel and the ui schema
    "test_translate_groups",  # the same translator, the same data
    "test_translate_localizable",  # the same translator, the same data
    "test_translate_interpolation_locals",  # the same translator, the same data
    "test_translate_platform_type_gate",  # the same translator, the type pairs and the catalog
    "test_translate_project_name_one_plane",  # the same translator, the ui vocabulary
    "test_translate_local_shadows_type",  # the same translator, the type pairs
    "test_translate_handler_and_field_names",  # the same translator, the metamodel and members
    "test_translate_codewrap",  # the code wrap tokenizes and parses the module
    "test_rule_yo_in_text",  # the rule reads the ui schema and the metamodel section names
    "test_commentfold",  # which node has room comes from the metamodel and the ui schema
    "test_rule_handler_signature",  # the rule reads the ui schema and parses the module
    "test_rule_translation_gaps",  # the translator reads the term pairs and the metamodel
    "test_rule_property_shadows_module",  # the rule reads the yaml keys and kinds from the metamodel
    "test_rule_unused_locals",  # the rules walk the parser's tree, the lexer reads language.json
    "test_rule_constructor_literal",  # the rule parses the module and reads the term pairs
}


def _has_data() -> bool:
    try:
        return bool(dataset.available_versions())
    except Exception:  # noqa: BLE001
        return False


def pytest_configure(config):
    config.addinivalue_line("markers", "needs_data: тесту нужны данные Элемента (лексер, датасет)")


def pytest_collection_modifyitems(config, items):
    if _has_data():
        return
    skip = pytest.mark.skip(
        reason="нет данных Элемента – сгенерируйте: python tools/extract.py --dist ..."
    )
    for item in items:
        module = getattr(item, "module", None)
        name = getattr(module, "__name__", "")
        if name in _DATA_DEPENDENT or item.get_closest_marker("needs_data"):
            item.add_marker(skip)


@pytest.fixture()
def mcp_module(monkeypatch):
    """The MCP server module imported against a stub FastMCP: its tools are plain functions.

    The [mcp] extra is not needed, and the module is dropped from sys.modules afterwards so a
    later import meets the real package (or another stub) rather than this one.
    """
    class _FakeMCP:
        def __init__(self, name):
            self.name = name
            self.tools = {}

        def tool(self):
            def deco(fn):
                self.tools[fn.__name__] = fn
                return fn

            return deco

    fast = types.ModuleType("mcp.server.fastmcp")
    fast.FastMCP = _FakeMCP
    monkeypatch.setitem(sys.modules, "mcp", types.ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "mcp.server", types.ModuleType("mcp.server"))
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fast)
    sys.modules.pop("xbsl.mcp_server", None)
    module = importlib.import_module("xbsl.mcp_server")
    yield module
    sys.modules.pop("xbsl.mcp_server", None)
