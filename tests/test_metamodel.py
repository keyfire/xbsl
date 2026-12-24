"""Runtime access to the configuration metamodel (xbsl/metamodel.py) and its LSP surface.

A tiny metamodel.json is written into a temporary data root - no distribution or generated data
needed, so these run in a public checkout too; the degradation path pins an empty root.
"""

import importlib
import json
import sys
import types

import pytest

from xbsl import dataset, metamodel

_VER = "9.9.9+0"
_MM = {
    "meta": {"element_version": _VER, "props": "typed"},
    "classes": {
        "AcmeCatalogDescriptor": {
            "props": {
                "Иерархический": {"kind": "boolean", "type": "boolean", "default": "false",
                                  "priority": 9550},
                "Представление": {"kind": "string", "type": "AttributeName", "priority": 9900},
                "Реквизиты": {"kind": "list", "item": "IAcmeAttribute",
                              "impl": "AcmeRegularAttribute", "dispatch": "Имя"},
                "ТабличныеЧасти": {"kind": "list", "item": "AcmeTabularDescriptor"},
            },
            "ext": ["AcmeElementBase"],
            "inline": ["AcmeStringLimits"],
        },
        # A dispatched collection: an ordinary attribute is the default implementation, the
        # built-in `Код` has a class of its own (the platform marks it with a presentation).
        "IAcmeAttribute": {"props": {"Имя": {"kind": "string"}}, "ext": []},
        "AcmeRegularAttributeDescriptor": {
            "props": {"Тип": {"kind": "type"}, "ЗначениеПоУмолчанию": {"kind": "string"},
                      "МаксимальнаяДлина": {"kind": "number"}},
            "ext": ["IAcmeAttribute"],
            "implName": "AcmeRegularAttribute",
        },
        "AcmeCodeAttribute": {
            "props": {
                "Длина": {"kind": "number"},
                "Автонумерация": {"kind": "boolean"},
                # a closed data-type constraint (@PossibleTypes): the panel gets options
                "Тип": {"kind": "type", "types": "Std::Type<Std::String|Std::Number>"},
                # an unresolvable member keeps the list open - offering everything beats
                # forbidding something legal
                "ЧужойТип": {"kind": "type", "types": "Std::Type<Std::Nope>"},
            },
            "ext": ["IAcmeAttribute"],
            "presents": "Код",
            "presentsEn": "Code",
        },
        # The same presentation in an unrelated family: a candidate must be assignable to the
        # collection's item type, otherwise `Код` of a catalog would pick this one.
        "AcmeReportCode": {"props": {"Чужое": {"kind": "string"}}, "ext": [], "presents": "Код"},
        "AcmeTabularDescriptor": {
            "props": {
                "Имя": {"kind": "string"},
                "МаксимальнаяДлина": {"kind": "number"},
                "Реквизиты": {"kind": "list", "item": "AcmeRegularAttributeDescriptor"},
            },
            "ext": [],
        },
        "AcmeElementBase": {
            "props": {
                "Поставщик": {"kind": "string", "type": "String", "alias": ["Разработчик"]},
                "ОбластьВидимости": {"kind": "enum", "enum": "VisibilityScopeEnum",
                                     "type": "VisibilityScopeEnum"},
            },
            "ext": [],
        },
        "AcmeStringLimits": {
            "props": {"МаксимальнаяДлина": {"kind": "number", "type": "int"}},
            "ext": [],
        },
        "AcmeDocDescriptor": {"props": {"Проведение": {"kind": "boolean"}}, "ext": []},
    },
    "enums": {"VisibilityScopeEnum": ["ВПодсистеме", "ВПроекте", "Глобально"]},
    "vid2class": {"Справочник": "AcmeCatalogDescriptor", "Документ": "AcmeDocDescriptor"},
    "vetted": ["Справочник"],
    "common": ["ВидЭлемента", "Ид", "Имя"],
}
#: The pre-typing shape: a class holds a plain list of property names and there is no `vetted`.
_MM_LEGACY = {
    "meta": {"element_version": _VER},
    "classes": {"AcmeCatalogDescriptor": {"props": ["Иерархический", "Представление"], "ext": []}},
    "vid2class": {"Справочник": "AcmeCatalogDescriptor"},
    "common": ["ВидЭлемента", "Имя"],
}


def _root(tmp_path, data):
    ver_dir = tmp_path / _VER
    ver_dir.mkdir()
    (ver_dir / "metamodel.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    # the term pairs a closed type constraint resolves through (Std::String -> Строка)
    (ver_dir / "terms.json").write_text(
        json.dumps({"types": {"Строка": "String", "Число": "Number"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "index.json").write_text(
        json.dumps({"available": [_VER], "default": _VER}), encoding="utf-8"
    )
    dataset.set_data_root(tmp_path)
    return tmp_path


@pytest.fixture
def mm_root(tmp_path):
    yield _root(tmp_path, _MM)
    dataset.set_data_root(None)


@pytest.fixture
def legacy_root(tmp_path):
    yield _root(tmp_path, _MM_LEGACY)
    dataset.set_data_root(None)


@pytest.fixture
def no_data(tmp_path):
    dataset.set_data_root(tmp_path)
    yield
    dataset.set_data_root(None)


# --- the runtime accessor ----------------------------------------------------------------


def test_properties_follow_inheritance_and_inline(mm_root):
    props = metamodel.properties("Справочник")
    assert props["Иерархический"]["kind"] == "boolean"
    assert props["Поставщик"]["kind"] == "string"  # from the base class
    assert props["МаксимальнаяДлина"]["kind"] == "number"  # spliced in by `inline`
    for key in ("ВидЭлемента", "Ид", "Имя"):
        assert key in props  # envelope keys apply to every kind


def test_properties_ordered_like_the_designer(mm_root):
    keys = list(metamodel.properties("Справочник"))
    assert keys[:2] == ["Представление", "Иерархический"]  # by IDE priority, highest first
    rest = keys[2:]
    assert rest == sorted(rest, key=lambda k: k)  # then alphabetically


def test_allowed_keys_accept_alternate_spellings(mm_root):
    keys = metamodel.allowed_keys("Справочник")
    assert "Поставщик" in keys and "Разработчик" in keys  # the legacy spelling is still valid
    assert "ВидЭлемента" in keys
    assert "НетТакого" not in keys


def test_vetted_is_narrower_than_the_mapping(mm_root):
    assert metamodel.is_vetted("Справочник")
    assert not metamodel.is_vetted("Документ")  # known to the panel, not judged by the rule
    assert metamodel.kinds() == ("Документ", "Справочник")
    assert metamodel.class_for_kind("Документ") == "AcmeDocDescriptor"


def test_enum_values_and_class_lookup(mm_root):
    assert metamodel.enum_values("VisibilityScopeEnum") == ("ВПодсистеме", "ВПроекте", "Глобально")
    assert metamodel.enum_values("Нет") == ()
    assert metamodel.has_class("AcmeStringLimits")
    assert metamodel.class_property_names("AcmeCatalogDescriptor") >= {"Иерархический", "Поставщик"}


def test_closed_type_constraint_resolves_into_options(mm_root):
    # the Код of a Справочник takes Строка or Число and nothing else - the panel must not
    # offer every type of the project
    props = metamodel.properties_of_class("AcmeCodeAttribute")
    assert props["Тип"]["options"] == ["Строка", "Число"]
    # an unresolvable member and an unconstrained type keep the list open
    assert "options" not in props["ЧужойТип"]
    reg = metamodel.properties_of_class("AcmeRegularAttributeDescriptor")
    assert "options" not in reg["Тип"]


def test_per_type_properties_carry_applicability(mm_root):
    # МаксимальнаяДлина belongs to the Строка attributes only - the documentation of every
    # object kind spells the applicability, and the properties panel filters by this field
    props = metamodel.properties_of_class("AcmeRegularAttributeDescriptor")
    assert props["МаксимальнаяДлина"]["applies"] == "string"
    assert "applies" not in props["ЗначениеПоУмолчанию"]  # a universal property stays universal


def test_applicability_needs_a_typed_item(mm_root):
    # a namesake property of a class WITHOUT a Тип must not inherit the annotation
    props = metamodel.properties_of_class("AcmeTabularDescriptor")
    assert "applies" not in props["МаксимальнаяДлина"]


@pytest.mark.needs_data
def test_live_attribute_properties_carry_applicability():
    # the guard over the generated data: the real attribute class is annotated
    dataset.set_data_root(None)
    props = metamodel.properties_of_class("CatalogRegularAttributeDescriptor")
    assert props["МаксимальнаяДлина"]["applies"] == "string"
    assert props["ДлинаЦелойЧасти"]["applies"] == "number"
    assert props["ПриУдаленииОбъектаПоСсылке"]["applies"] == "reference"
    assert "applies" not in props["Тип"]


@pytest.mark.needs_data
def test_live_code_attribute_type_is_closed():
    # the guard over the generated data: the real metamodel constrains the Код this way
    dataset.set_data_root(None)
    props = metamodel.properties_of_class("CodeAttributeDescriptor")
    assert props["Тип"]["options"] == ["Строка", "Число"]


def test_item_class_of_a_collection_uses_the_default_implementation(mm_root):
    cls = metamodel.item_class("Справочник", (("Реквизиты", "Срок"),))
    assert cls == "AcmeRegularAttributeDescriptor"  # resolved through implName, not by guessing
    props = metamodel.properties_of_class(cls)
    assert set(props) >= {"Тип", "ЗначениеПоУмолчанию", "Имя"}  # own plus inherited
    assert "ВидЭлемента" not in props  # the envelope belongs to elements, not to their items


def test_item_class_dispatches_by_the_item_name(mm_root):
    assert metamodel.item_class("Справочник", (("Реквизиты", "Код"),)) == "AcmeCodeAttribute"
    props = metamodel.properties_of_class("AcmeCodeAttribute")
    assert set(props) >= {"Длина", "Автонумерация"}
    assert "ЗначениеПоУмолчанию" not in props  # a built-in attribute is NOT an ordinary one


def test_item_class_dispatches_by_the_english_spelling_too(mm_root):
    """A source written in English names the built-in the English way, and the metamodel
    annotation states that spelling - a hand-written pair used to stand in for it."""
    assert metamodel.item_class("Справочник", (("Реквизиты", "Code"),)) == "AcmeCodeAttribute"
    assert metamodel.dispatch_english("AcmeCodeAttribute") == "Code"
    # A class the annotation names in one language only answers with nothing rather than a guess.
    assert metamodel.dispatch_english("AcmeReportCode") is None


def test_item_class_ignores_a_namesake_from_another_family(mm_root):
    # AcmeReportCode also presents itself as `Код` but is not an IAcmeAttribute.
    assert metamodel.item_class("Справочник", (("Реквизиты", "Код"),)) != "AcmeReportCode"


def test_item_class_walks_a_nested_path(mm_root):
    cls = metamodel.item_class("Справочник", (("ТабличныеЧасти", "Шаги"), ("Реквизиты", "Готово")))
    assert cls == "AcmeRegularAttributeDescriptor"
    assert metamodel.item_class("Справочник", (("ТабличныеЧасти", "Шаги"),)) == "AcmeTabularDescriptor"


def test_item_class_of_an_unknown_path_is_none(mm_root):
    assert metamodel.item_class("Справочник", (("НетТакого", "X"),)) is None
    assert metamodel.item_class("Справочник", (("Иерархический", "X"),)) is None  # not a collection
    assert metamodel.item_class("НетТакогоВида", (("Реквизиты", "X"),)) is None


#: An interface component the way the platform declares it: the kind maps to the light model
#: read first (a property of it is a name and a type), the component itself is read by the
#: descriptor whose property also carries a default value.
_COMPONENT_CLASSES = {
    "ComponentModel": {"props": {"Свойства": {"kind": "list", "item": "PropertyModel"}},
                       "ext": []},
    "PropertyModel": {"props": {"Тип": {"kind": "string"}}, "ext": []},
    "UserUiComponentDescriptor": {
        "props": {"Свойства": {"kind": "list", "item": "PropertyDescriptor"}}, "ext": [],
    },
    "PropertyDescriptor": {
        "props": {"Тип": {"kind": "type"}, "ЗначениеПоУмолчанию": {"kind": "block"}},
        "ext": [],
    },
}


def _component_root(tmp_path, classes):
    data = {**_MM, "classes": {**_MM["classes"], **classes},
            "vid2class": {**_MM["vid2class"], "КомпонентИнтерфейса": "ComponentModel"}}
    return _root(tmp_path, data)


def test_the_items_of_a_component_are_read_by_its_descriptor(tmp_path):
    _component_root(tmp_path, _COMPONENT_CLASSES)
    try:
        assert metamodel.item_class("КомпонентИнтерфейса", (("Свойства", "X"),)) == "PropertyDescriptor"
        # The top level stays with the kind's own class.
        assert metamodel.item_class("КомпонентИнтерфейса", ()) == "ComponentModel"
    finally:
        dataset.set_data_root(None)


def test_data_without_the_descriptor_keeps_the_kind_s_own_class(tmp_path):
    classes = {k: v for k, v in _COMPONENT_CLASSES.items() if k != "UserUiComponentDescriptor"}
    _component_root(tmp_path, classes)
    try:
        assert metamodel.item_class("КомпонентИнтерфейса", (("Свойства", "X"),)) == "PropertyModel"
    finally:
        dataset.set_data_root(None)


def test_legacy_data_reads_as_untyped_properties(legacy_root):
    props = metamodel.properties("Справочник")
    assert props["Иерархический"] == {}  # names only - the panel falls back to text editors
    assert metamodel.is_vetted("Справочник")  # without `vetted` the mapping itself is the list
    assert metamodel.allowed_keys("Справочник") == frozenset(
        {"Иерархический", "Представление", "ВидЭлемента", "Имя"}
    )


def test_degrades_without_data(no_data):
    assert not metamodel.available()
    assert metamodel.properties("Справочник") == {}
    assert metamodel.allowed_keys("Справочник") == frozenset()
    assert not metamodel.is_vetted("Справочник")


def test_localized_keeps_names_without_term_pairs(mm_root):
    props = metamodel.properties("Справочник")
    assert metamodel.localized(props, "ru") is props
    assert set(metamodel.localized(props, "en")) == set(props)  # no terms.json - Russian stays


# --- the languages a project may be localized into ----------------------------------------


#: The language table as the extractor writes it. The modes are the test's own: what is
#: tested is how a project's mode is held against them, not the platform's numbers.
_LANGUAGE_ROWS = [
    {"ru": "Английский", "en": "English", "code": "en", "since": "1.0"},
    {"ru": "Русский", "en": "Russian", "code": "ru", "since": "1.0"},
    {"ru": "Вьетнамский", "en": "Vietnamese", "code": "vi", "since": "9.1"},
]


@pytest.fixture
def languages_root(tmp_path):
    yield _root(tmp_path, {**_MM, "languages": _LANGUAGE_ROWS})
    dataset.set_data_root(None)


def test_the_languages_come_from_the_data_in_its_order(languages_root):
    assert [language.code for language in metamodel.languages()] == ["en", "ru", "vi"]
    vietnamese = metamodel.languages()[2]
    assert (vietnamese.russian, vietnamese.english, vietnamese.since) == (
        "Вьетнамский", "Vietnamese", "9.1")


def test_a_language_answers_to_either_name_and_to_its_code_in_any_case(languages_root):
    for value in ("Вьетнамский", "вьетнамский", "Vietnamese", "vi", "Vi", "VI", " 'Vi' "):
        assert metamodel.language_named(value).code == "vi", value
    assert metamodel.language_named("Эльфийский") is None
    assert metamodel.language_named("") is None


def test_a_language_is_available_from_the_mode_it_appeared_in(languages_root):
    vietnamese = metamodel.language_named("vi")
    assert not metamodel.language_available(vietnamese, "9.0")
    assert metamodel.language_available(vietnamese, "9.1")
    assert metamodel.language_available(vietnamese, "9.12")  # compared as numbers, not text
    # A project naming no mode, or a mode the data cannot read, is not limited: the platform
    # then goes by its newest mode.
    assert metamodel.language_available(vietnamese, None)
    assert metamodel.language_available(vietnamese, "latest")


def test_data_without_the_table_knows_the_two_base_languages(mm_root):
    """Data extracted before the table existed - the base two stand in, every mode has them."""
    assert [language.code for language in metamodel.languages()] == ["en", "ru"]
    assert metamodel.language_named("Английский").english == "English"
    assert metamodel.language_named("Вьетнамский") is None


def test_the_base_languages_stand_without_any_data(no_data):
    assert [language.russian for language in metamodel.languages()] == ["Английский", "Русский"]


# --- MCP ---------------------------------------------------------------------------------


@pytest.fixture()
def mcp_module(monkeypatch):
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


def test_mcp_metadata_schema(mcp_module, mm_root):
    assert "metadata_schema" in mcp_module.mcp.tools
    kinds = mcp_module.metadata_schema()
    assert kinds["kinds"] == ["Документ", "Справочник"]
    one = mcp_module.metadata_schema("Справочник")
    assert one["props"]["Иерархический"]["kind"] == "boolean"
    assert one["enums"]["VisibilityScopeEnum"] == ["ВПодсистеме", "ВПроекте", "Глобально"]


def test_a_value_is_available_between_the_modes_its_record_names(tmp_path):
    """The mode a value appeared in and the last mode that has it both count; a value without
    a record, a mode the data cannot read and an unknown project mode limit nothing."""
    dated = {**_MM, "enum_items": {"VisibilityScopeEnum": {
        "ВПодсистеме": {"en": "InSubsystem", "since": "9.1"},
        "Глобально": {"en": "Global", "since": "8.2", "until": "9.0"},
        "ВПроекте": {"en": "InProject", "until": "later"},
    }}}
    _root(tmp_path, dated)
    try:
        available = [(value, mode) for value in metamodel.enum_values("VisibilityScopeEnum")
                     for mode in ((8, 0), (8, 2), (9, 0), (9, 1))
                     if metamodel.enum_value_available("VisibilityScopeEnum", value, mode)]
        assert available == [
            ("ВПодсистеме", (9, 1)),
            ("ВПроекте", (8, 0)), ("ВПроекте", (8, 2)), ("ВПроекте", (9, 0)), ("ВПроекте", (9, 1)),
            ("Глобально", (8, 2)), ("Глобально", (9, 0)),
        ]
        assert metamodel.enum_value_modes("VisibilityScopeEnum", "Глобально") == ("8.2", "9.0")
        assert metamodel.enum_value_available("VisibilityScopeEnum", "ВПодсистеме", None)
        assert metamodel.enum_value_english("VisibilityScopeEnum", "Глобально") == "Global"
        assert metamodel.enum_value_english("VisibilityScopeEnum", "Нигде") is None
    finally:
        dataset.set_data_root(None)


def test_legacy_data_limits_no_value_and_spells_none(legacy_root):
    assert metamodel.enum_value_modes("VisibilityScopeEnum", "Глобально") == (None, None)
    assert metamodel.enum_value_available("VisibilityScopeEnum", "Глобально", (9, 0))
    assert metamodel.enum_value_english("VisibilityScopeEnum", "Глобально") is None


def test_mcp_metadata_schema_names_the_modes_a_value_is_limited_to(mcp_module, tmp_path):
    """The values keep their list; the ones a compatibility mode limits come with the limits,
    and an answer with nothing limited has no such section at all."""
    dated = {**_MM, "enum_items": {"VisibilityScopeEnum": {
        "ВПодсистеме": {"en": "InSubsystem", "since": "9.1"},
        "ВПроекте": {"en": "InProject"},
        "Глобально": {"en": "Global", "until": "9.0"},
    }}}
    _root(tmp_path, dated)
    try:
        one = mcp_module.metadata_schema("Справочник")
        assert one["enums"]["VisibilityScopeEnum"] == ["ВПодсистеме", "ВПроекте", "Глобально"]
        assert one["enum_modes"] == {"VisibilityScopeEnum": {
            "ВПодсистеме": {"since": "9.1"}, "Глобально": {"until": "9.0"}}}
        assert "enum_modes" not in mcp_module.metadata_schema("Документ")
    finally:
        dataset.set_data_root(None)


def test_mcp_metadata_schema_of_a_collection_item(mcp_module, mm_root):
    item = mcp_module.metadata_schema("Справочник", ["Реквизиты"], ["Срок"])
    assert item["class"] == "AcmeRegularAttributeDescriptor"
    assert "Тип" in item["props"] and "Иерархический" not in item["props"]
    code = mcp_module.metadata_schema("Справочник", ["Реквизиты"], ["Код"])
    assert code["class"] == "AcmeCodeAttribute" and "Длина" in code["props"]
    nowhere = mcp_module.metadata_schema("Справочник", ["НетТакого"], ["X"])
    assert nowhere["props"] == {}


def test_mcp_empty_answer_names_the_data_it_speaks_for(mcp_module, mm_root):
    """An unknown kind gets the data root and the known kinds, not a bare emptiness.

    The failure this prevents: a server started before the data was regenerated answers from
    its own copy, and `{"props": {}, "class": null}` reads as "the platform has no such
    kind" - which is how three kinds of a new build looked for a whole session.
    """
    answer = mcp_module.metadata_schema("ЖурналДанных")
    assert answer["class"] is None and answer["props"] == {}
    assert str(mm_root) in answer["data"]["root"]
    assert answer["known_kinds"] == ["Документ", "Справочник"]
    # a kind the data DOES know says nothing of the sort
    assert "known_kinds" not in mcp_module.metadata_schema("Справочник")


def test_mcp_metadata_schema_degrades_without_data(mcp_module, no_data):
    assert mcp_module.metadata_schema() == {"available": False}


# --- LSP ---------------------------------------------------------------------------------

pygls = pytest.importorskip("pygls", reason="LSP-методы проверяются при установленном extra [lsp]")


def _server_features():
    from xbsl import lsp as lsp_module

    server = lsp_module._make_server()
    fm = getattr(server.lsp, "fm", None) or getattr(server.lsp, "_features", None)
    return getattr(fm, "features", fm)


def test_lsp_metadata_schema_registered():
    assert "xbsl/metadataSchema" in _server_features()


def test_lsp_metadata_schema_kinds_and_properties(mm_root):
    features = _server_features()
    kinds = features["xbsl/metadataSchema"](None)
    assert kinds["available"] is True and kinds["kinds"] == ["Документ", "Справочник"]
    one = features["xbsl/metadataSchema"]({"kind": "Справочник"})
    assert one["class"] == "AcmeCatalogDescriptor"
    assert one["props"]["Иерархический"]["default"] == "false"
    assert one["enums"]["VisibilityScopeEnum"] == ["ВПодсистеме", "ВПроекте", "Глобально"]
    unknown = features["xbsl/metadataSchema"]({"kind": "НетТакого"})
    assert unknown["props"] == {}


def test_lsp_metadata_schema_of_a_collection_item(mm_root):
    features = _server_features()
    ask = features["xbsl/metadataSchema"]
    item = ask({"kind": "Справочник", "sections": ["Реквизиты"], "names": ["Срок"]})
    assert item["class"] == "AcmeRegularAttributeDescriptor"
    assert "ЗначениеПоУмолчанию" in item["props"]
    code = ask({"kind": "Справочник", "sections": ["Реквизиты"], "names": ["Код"]})
    assert code["class"] == "AcmeCodeAttribute" and "Автонумерация" in code["props"]
    # A name is optional: without it the collection falls back to its default implementation.
    unnamed = ask({"kind": "Справочник", "sections": ["Реквизиты"]})
    assert unnamed["class"] == "AcmeRegularAttributeDescriptor"
    nested = ask({
        "kind": "Справочник",
        "sections": ["ТабличныеЧасти", "Реквизиты"],
        "names": ["Шаги", "Готово"],
    })
    assert nested["class"] == "AcmeRegularAttributeDescriptor"
    assert ask({"kind": "Справочник", "sections": ["НетТакого"], "names": ["X"]})["props"] == {}


def test_lsp_metadata_schema_degrades_without_data(no_data):
    assert _server_features()["xbsl/metadataSchema"](None) == {"available": False}


# --- the element key pairs (xbsl/metaKeys) -------------------------------------------------


_MM_BILINGUAL = {
    "meta": {"element_version": _VER, "props": "typed"},
    "classes": {
        "AcmeCatalogDescriptor": {
            "props": {
                "Реквизиты": {"kind": "list", "item": "AcmeTabularDescriptor", "en": "Attributes"},
                "ТабличныеЧасти": {"kind": "list", "item": "AcmeTabularDescriptor",
                                   "en": "TabularParts"},
                # a property the platform spells the same way in both languages
                "Ид": {"kind": "string", "en": "Ид"},
                # a property the platform does not translate at all
                "Иерархический": {"kind": "boolean"},
            },
        },
        # A section item is a class of its own, and the tree descends into it: its own
        # `Реквизиты` must land in the map as well.
        "AcmeTabularDescriptor": {"props": {"Реквизиты": {"kind": "list", "en": "Attributes"}}},
    },
    "vid2class": {"Справочник": "AcmeCatalogDescriptor"},
    "common": [],
}


@pytest.fixture
def bilingual_root(tmp_path):
    yield _root(tmp_path, _MM_BILINGUAL)
    dataset.set_data_root(None)


def test_key_aliases_pairs_come_from_the_classes(bilingual_root):
    pairs = metamodel.key_aliases()
    assert pairs["Attributes"] == "Реквизиты"
    assert pairs["TabularParts"] == "ТабличныеЧасти"
    # A name spelled the same in both languages is not a pair, and an untranslated property
    # contributes nothing - the map must not invent an English spelling.
    assert "Ид" not in pairs
    assert "Иерархический" not in pairs and "Hierarchical" not in pairs


def test_lsp_meta_keys_registered_and_degrades_without_data(bilingual_root, tmp_path):
    features = _server_features()
    assert "xbsl/metaKeys" in features
    answer = features["xbsl/metaKeys"](None)
    assert answer["available"] is True
    assert answer["aliases"]["Attributes"] == "Реквизиты"
    dataset.set_data_root(tmp_path / "empty")
    metamodel._reset()
    assert _server_features()["xbsl/metaKeys"](None) == {"available": False, "aliases": {}}
