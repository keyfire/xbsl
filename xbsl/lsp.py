"""The xbsl LSP server (`xbsl-lsp`, extra [lsp]).

Consolidates into one long-lived process what the VS Code extension used to do via CLI
calls: the language data and the project index are loaded once and stay in memory, so
every keystroke does not pay for interpreter startup and dataset loading.

Features:
    - live per-file diagnostics on open and change (file-scope rules, debounced);
    - whole-project diagnostics on save (file and project rules over the source root, file
      rules over the translation dictionary that serves the project); an open document the
      pass does not read keeps the findings of its own per-file check until it is closed;
    - go-to-definition, completion and hover over the in-memory project index;
    - quick fix (code action) for findings that carry a mechanical fix.

The source root defaults to the workspace folder; if the project lives deeper in the
repository, pass `--project-root PATH` (absolute or relative to that folder) - the
equivalent of the extension's `xbsl.projectRoot` setting. A root given this way also bounds
the yaml the server judges: a yaml document outside it gets diagnostics only when it is a file
of the project's translation dictionary (see `in_project_scope`). Other flags: `--select`,
`--ignore`, `--enable` (comma-separated rule sets), `--data-dir` (Element data root),
`--baseline` (baseline file - excluded findings are suppressed here too, as in the CLI).
Flags, rather than initializationOptions, make it equally easy to launch the server from
VS Code, Neovim or JetBrains.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import threading
import time
from threading import Event
from functools import lru_cache
from pathlib import Path
from typing import Optional

try:
    from lsprotocol import types as lsp
    from pygls.server import LanguageServer
except ImportError:  # pragma: no cover - the extra is not installed
    lsp = None
    LanguageServer = None

from xbsl import (
    __version__, baseline, bindingcomplete, cijob, dataset, doccomments, docs, engine, environment,
    formedits, formhandlers, formmodel, formsearch, freshness, i18n, indexer, lsp_doc, metamodel,
    resources, scaffold, templates, uischema,
)
from xbsl.diagnostics import Diagnostic, Severity
from xbsl.templates import Template, TemplateError
from xbsl.translation import dictionary as translation_dictionary
from xbsl.lsp_nav import (
    CHAIN_TAIL_RE,
    IndexLookup,
    chain_at,
    resolve_completions,
    resolve_definition,
    resolve_hover,
    resolve_references,
    stdlib_global_hover,
    stdlib_member_hover,
)
from xbsl.rules import comment_names
from xbsl.rules._syntax import (
    chain_type_at,
    enclosing_constructor,
    local_var_names,
    local_var_types,
    pair_yaml_names,
    query_aliases,
    query_ranges,
    query_row_columns,
)


def _word_at(line_text: str, character: int) -> str:
    """Identifier under the cursor in the line (letters/digits/underscore), or an empty string."""
    n = len(line_text)
    if n == 0:
        return ""
    c = max(0, min(character, n))
    is_word = lambda ch: ch.isalnum() or ch == "_"
    start = c
    while start > 0 and is_word(line_text[start - 1]):
        start -= 1
    end = c
    while end < n and is_word(line_text[end]):
        end += 1
    return line_text[start:end]


def _param(params: object, name: str, default: object = None) -> object:
    """Field value from custom LSP request params (a pygls object or a dict)."""
    if params is None:
        return default
    if isinstance(params, dict):
        return params.get(name, default)
    return getattr(params, name, default)


def _opt_str(params: object, name: str) -> Optional[str]:
    value = _param(params, name)
    return str(value) if value is not None else None


def _opt_str_list(params: object, name: str) -> list[str]:
    """A flat array parameter - the shape custom requests use for anything list-like."""
    value = _param(params, name)
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value]


def open_doc_source(open_docs: dict, path: Path) -> Optional[str]:
    """The source text of the open editor document for `path`, or None when it is not open.

    The open-document map is keyed by the client's uri string, which is normalized differently
    from the server's own (VS Code sends `file:///d%3A/...`, pygls builds `file:///d:/...`), so a
    plain `uri in open_docs` check misses and the caller would fall back to the STALE file on
    disk - fatal for edit offsets computed for the live buffer. Match by the resolved filesystem
    path instead (case-insensitive), which both uri spellings agree on.
    """
    from pygls import uris

    own = uris.from_fs_path(str(path))
    if own and own in open_docs:
        return getattr(open_docs[own], "source", None)
    target = os.path.normcase(os.path.normpath(str(path)))
    for key, doc in open_docs.items():
        fp = uris.to_fs_path(key)
        if fp and os.path.normcase(os.path.normpath(fp)) == target:
            return getattr(doc, "source", None)
    return None


def _plain_params(value: object) -> object:
    """Recursively convert LSP request params into plain Python data.

    pygls deserializes the params of a CUSTOM request into nested namedtuples
    (``pygls.protocol._dict_to_object``): they have neither ``__dict__`` nor
    pair-wise iteration, so both ``vars()`` and ``dict()`` on them raise
    TypeError. Dicts arrive from direct calls (tests, other clients) and pass
    through; objects with ``__dict__`` cover SimpleNamespace-like spellings.
    """
    if isinstance(value, dict):
        return {str(k): _plain_params(v) for k, v in value.items()}
    if isinstance(value, tuple) and hasattr(value, "_asdict"):  # namedtuple
        return {str(k): _plain_params(v) for k, v in value._asdict().items()}
    if isinstance(value, (list, tuple)):
        return [_plain_params(v) for v in value]
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return {str(k): _plain_params(v) for k, v in vars(value).items()}
    return value


# Operation-argument keys xbsl/formEdit accepts directly in params (the flat form the
# VS Code panels send). camelCase spellings are normalized by formedits.apply_operation.
_FORM_EDIT_ARG_KEYS = (
    "node", "key", "value", "valueYaml", "parent", "slot", "type", "name",
    "before", "after", "newParent", "container", "newName",
    # wave-3 operations: insert_fragment and property_retype
    "fragment", "newType",
    # wave-5 batch operations (move_nodes/remove_nodes): an ARRAY of node-id strings.
    # An array of scalars survives the pygls params deserialization as is (only nested
    # OBJECTS become namedtuples) - _plain_params passes the strings through untouched.
    "nodes",
)

FILE_DEBOUNCE_S = 0.3
PROJECT_DEBOUNCE_S = 0.7

_PROJECT_PROGRESS_INTERVAL = 0.2
_PROJECT_STAGES = {
    "wait": 1, "index": 2, "read": 3, "file": 4,
    "project": 5, "dictionary": 6, "publish": 7, "done": 8,
}
i18n.register({
    "lsp.check.title": {"ru": "Переиндексация и проверка проекта", "en": "Reindex and check the project"},
    "lsp.check.wait": {"ru": "Ожидание активной проверки", "en": "Waiting for an active check"},
    "lsp.check.index": {"ru": "Индекс", "en": "Index"},
    "lsp.check.read": {"ru": "Чтение файлов", "en": "Reading sources"},
    "lsp.check.file": {"ru": "Файлы", "en": "File rules"},
    "lsp.check.project": {"ru": "Правила проекта", "en": "Project rules"},
    "lsp.check.dictionary": {"ru": "Словарь перевода", "en": "Translation dictionary"},
    "lsp.check.publish": {"ru": "Публикация диагностик", "en": "Publishing diagnostics"},
    "lsp.check.done": {"ru": "Готово", "en": "Done"},
    "lsp.check.stage": {"ru": "Этап {stage}/8: {phase}", "en": "Stage {stage}/8: {phase}"},
    "lsp.check.counts": {
        "ru": "{stage} {percent}% – {completed}/{total}; осталось {remaining}",
        "en": "{stage} {percent}% – {completed}/{total}; {remaining} remaining",
    },
    "lsp.check.empty": {
        "ru": "{stage} – {completed}/{total}; осталось {remaining}",
        "en": "{stage} – {completed}/{total}; {remaining} remaining",
    },
    "lsp.check.rule": {"ru": "{stage} – {title}", "en": "{stage} – {title}"},
    "lsp.check.completed": {"ru": "Проверка проекта завершена.", "en": "Project check completed."},
    "lsp.check.failed": {"ru": "Проверка проекта не завершена.", "en": "Project check did not complete."},
    "lsp.check.canceled": {"ru": "Проверка проекта отменена.", "en": "Project check canceled."},
})


class _ProjectCheckCancelled(RuntimeError):
    pass


class _ProjectProgress:
    """Client-scoped work-done progress with actual per-stage counts and a heartbeat."""

    def __init__(self, server, token: int | str) -> None:
        self.server = server
        self.token = token
        self.phase = "wait"
        self.completed = 0
        self.detail = ""
        self.total: Optional[int] = None
        self.last_sent = time.monotonic()
        self.lock = threading.Lock()
        self.stopped = Event()
        self.server.progress.begin(token, lsp.WorkDoneProgressBegin(
            title=i18n.t("lsp.check.title"), cancellable=True, message=self._message(),
        ))
        self.worker = threading.Thread(target=self._heartbeat, daemon=True)
        self.worker.start()

    def _message(self) -> str:
        stage = i18n.t("lsp.check.stage", stage=_PROJECT_STAGES[self.phase],
                       phase=i18n.t("lsp.check." + self.phase))
        message = stage
        if self.total is not None:
            values = {"stage": stage, "completed": self.completed, "total": self.total,
                      "remaining": max(0, self.total - self.completed)}
            message = (i18n.t("lsp.check.counts", percent=100 * self.completed // self.total, **values)
                       if self.total else i18n.t("lsp.check.empty", **values))
        if self.phase == "project" and self.detail:
            message = i18n.t("lsp.check.rule", stage=message, title=self.detail)
        return message

    def _canceled(self) -> bool:
        future = self.server.progress.tokens.get(self.token)
        return future is not None and future.cancelled()

    def check_cancel(self) -> None:
        if self._canceled():
            raise _ProjectCheckCancelled(i18n.t("lsp.check.canceled"))

    def _report(self, *, percentage: Optional[int] = None) -> None:
        self.server.progress.report(self.token, lsp.WorkDoneProgressReport(
            cancellable=True, message=self._message(), percentage=percentage,
        ))
        self.last_sent = time.monotonic()

    def update(self, phase: str, completed: int, total: Optional[int], label: str = "") -> None:
        self.check_cancel()
        with self.lock:
            boundary = phase != self.phase or total != self.total or (
                total is not None and total > 0 and completed == total and self.completed < completed
            )
            self.phase, self.completed, self.total = phase, completed, total
            self.detail = label if phase == "project" else ""
            if boundary or time.monotonic() - self.last_sent >= _PROJECT_PROGRESS_INTERVAL:
                self._report()

    def _heartbeat(self) -> None:
        while not self.stopped.wait(_PROJECT_PROGRESS_INTERVAL):
            with self.lock:
                if self._canceled():
                    return
                self._report()

    def finish(self, result: Optional[dict]) -> None:
        self.stopped.set()
        self.worker.join(timeout=1)
        try:
            with self.lock:
                if result and result.get("ok"):
                    self.phase, self.completed, self.total = "done", 1, 1
                    self._report(percentage=100)
                    message = i18n.t("lsp.check.completed")
                else:
                    message = i18n.t("lsp.check.canceled" if result and result.get("canceled")
                                     else "lsp.check.failed")
                self.server.progress.end(self.token, lsp.WorkDoneProgressEnd(message=message))
        finally:
            self.server.progress.tokens.pop(self.token, None)


_SEVERITY = {"error": 1, "warning": 2, "info": 3}  # DiagnosticSeverity
_COMPLETION_KINDS = {
    "object": 7,  # Class
    "enum": 13,
    "family": 7,
    "field": 5,  # Field
    "tabular": 5,  # Field
    "localType": 22,  # Struct
    "enumMember": 20,
    "method": 2,  # Method
    "component": 6,  # Variable
    "snippet": 15,  # Snippet - a code template
}

#: Templates are offered ahead of everything else, the way EDT lists them first: the editor
#: sorts by sortText, and without one it would rank a template against names alphabetically.
_SORT_TEMPLATE = "0"
_SORT_REST = "1"
#: Within the ordinary names, the ones written in the project's own language come first.
_SORT_OWN_LANGUAGE = "0"
_SORT_OTHER_LANGUAGE = "1"

#: The name a form module reaches its components by; both spellings, as the parser does.
COMPONENTS_ROOT = "Компоненты"

_CYRILLIC = re.compile(r"[А-Яа-яЁё]")
#: `ЯзыкРазработки` of Проект.yaml; the platform standard asks for Russian, so that is the
#: default when the file says nothing.
_DEV_LANGUAGE_RE = re.compile(r"(?m)^ЯзыкРазработки:\s*(\S+)")


@lru_cache(maxsize=8)
def _project_language(root: Optional[str]) -> str:
    """"ru" or "en" - the language the project's sources are written in.

    The platform is bilingual and every stdlib member has both spellings, so completion would
    otherwise offer a Russian project the English half of the catalog interleaved with its own
    names. Read from the nearest Проект.yaml under the workspace root.
    """
    if not root:
        return "ru"
    descriptors = [p for name in ("Проект.yaml", "Project.yaml")
                   for p in Path(root).rglob(name)]
    for candidate in sorted(descriptors)[:1]:
        match = _DEV_LANGUAGE_RE.search(candidate.read_text(encoding="utf-8", errors="replace"))
        if match:
            return "ru" if _CYRILLIC.search(match.group(1)) else "en"
    return "ru"


@lru_cache(maxsize=8)
def _project_descriptor(root: str) -> Optional[Path]:
    """The nearest Проект.yaml under the workspace root - the project whose language the
    completion speaks (see _project_language) - or None outside a project."""
    descriptors = [p for name in ("Проект.yaml", "Project.yaml")
                   for p in Path(root).rglob(name)]
    return min(descriptors) if descriptors else None


def _project_mode(root: Optional[str]) -> Optional[tuple[int, ...]]:
    """The compatibility mode the project under the workspace root is read in, None when unknown.

    Read the way the build reads it (resources.project_compatibility): a description without a
    mode, or with one the platform does not support, is read in the newest mode. Read on every
    call - only the place of the description is remembered - so an edit of the mode shows at
    the next request.
    """
    descriptor = _project_descriptor(root) if root else None
    return resources.project_compatibility(descriptor.parent) if descriptor else None


def enum_values_in(name: str, lang: str, mode: Optional[tuple[int, ...]] = None) -> list[str]:
    """The values of a metamodel enumeration a project may write, spelled in its language.

    An English project spells a value the way ITS enumeration does in metamodel.json, as the
    translator writes it: the same Russian word is `Normal` for the importance of a command and
    `Usual` for the importance of a favorite, and the flat table of enumeration values holds no
    such word at all - read through it, the panel of an English project would offer the word in
    Russian. A value the compatibility mode of the project does not have - added in a newer
    mode, or taken off after an older one - is not offered; an unknown mode limits nothing.
    """
    values = [value for value in metamodel.enum_values(name)
              if metamodel.enum_value_available(name, value, mode)]
    if lang != "en":
        return values
    from xbsl.translation import platform_map  # the translator's per-enumeration spellings

    return [platform_map.enum_value_english(name, value) or value for value in values]


def _label_language(label: str) -> str:
    return "ru" if _CYRILLIC.search(label) else "en"


def _sort_text(entry: dict, project_language: str) -> str:
    """sortText: templates first, then the names of the project's own language."""
    if entry["kind"] == "snippet":
        return _SORT_TEMPLATE + entry["label"]
    own = _label_language(entry["label"]) == project_language
    return _SORT_REST + (_SORT_OWN_LANGUAGE if own else _SORT_OTHER_LANGUAGE) + entry["label"]


class _State:
    def __init__(self) -> None:
        self.root: Optional[Path] = None
        self.project_root_arg: Optional[str] = None
        self.baseline_arg: Optional[str] = None
        self.baseline: Optional[Path] = None
        self.select: Optional[set[str]] = None
        self.ignore: Optional[set[str]] = None
        self.enable: Optional[set[str]] = None
        # The other systems the project names in its comments, for comment/unknown-name.
        self.other_systems: list[str] = []
        self.lookup: Optional[IndexLookup] = None
        # The builtin templates plus the user's file, merged once at startup. The file is
        # re-read on the xbsl/templatesReload request, so the panel's edits show up without
        # a restart of the server.
        self.templates_arg: Optional[str] = None
        self.templates_path: Optional[Path] = None
        self.templates: list[Template] = []
        self.dirty: set[str] = set()  # keys changed since the last save
        # key -> the uri diagnostics were published at (see uri_key)
        self.published: dict[str, str] = {}
        # Project-scope findings of the last whole-project pass, by key (see uri_key). A
        # per-file pass (on open and on every keystroke) runs file rules only - without this
        # the project findings of the opened file would vanish from the Problems panel until
        # the next save, which is exactly how it looked to the user.
        self.project_diags: dict[str, list[Diagnostic]] = {}
        # The keys of the files the last whole-project pass read, None before the first pass. A
        # document outside this set - a module opened outside the root - owes its findings to
        # the per-file pass alone, so the whole-project pass must not answer for it.
        self.pass_read: Optional[set[str]] = None
        self.file_timers: dict[str, threading.Timer] = {}
        self.project_timer: Optional[threading.Timer] = None
        self.project_lock = threading.Lock()
        # The index has a lock of its own: a navigation request builds it right away when
        # the background pass has not got there yet, and must not wait for the project lint.
        self.index_lock = threading.Lock()
        # What `--as-ci` came to: the answer of the xbsl/ciStatus request. None when the
        # server was not asked for the parity at all. The editor has no other way to learn
        # it - the adoption happens once, at startup, and a line in the output channel is
        # not something anyone reads while judging a finding.
        self.ci: Optional[dict] = None
        # The stale states the editor was told about, (reason, what is on disk): once per
        # state, not on every keystroke (see tell_if_stale).
        self.stale_told: set[tuple[str, str]] = set()


STATE = _State()


def _rule_set(raw: object) -> Optional[set[str]]:
    if not raw:
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw]
    else:
        return None
    return {p for p in parts if p} or None


def apply_baseline_file(diags: list[Diagnostic], path: Optional[Path]) -> tuple[list[Diagnostic], Optional[str]]:
    """Suppresses findings excluded by the baseline: (remaining, problem text or None).

    The file is read on every run: it is small, and external edits (an exclusion written
    by the extension, git pull) are picked up without restarting the server. A missing
    file is not an error: it will appear with the first exclusion; a corrupted one is a
    problem and is reported.
    """
    if path is None or not path.is_file():
        return diags, None
    try:
        data = baseline.load(path)
    except baseline.BaselineError as exc:
        return diags, str(exc)
    kept, _suppressed, _unused, _stale = baseline.apply(diags, data, path.parent)
    return kept, None


def _offset_to_position(text: str, offset: int) -> tuple[int, int]:
    offset = max(0, min(offset, len(text)))
    line = text.count("\n", 0, offset)
    start = text.rfind("\n", 0, offset) + 1
    return line, offset - start


def _word_end(line_text: str, col0: int) -> int:
    end = col0
    while end < len(line_text) and (line_text[end].isalnum() or line_text[end] == "_"):
        end += 1
    return max(end, col0 + 1)


def _to_lsp_diag(d: Diagnostic, doc_text: Optional[str]) -> "lsp.Diagnostic":
    line0 = max(0, d.line - 1)
    col0 = max(0, d.col - 1)
    end_col = col0 + 1
    if doc_text is not None:
        lines = doc_text.split("\n")
        if line0 < len(lines):
            end_col = _word_end(lines[line0], col0)
    data: Optional[dict] = None
    if d.fix is not None and doc_text is not None:
        sl, sc = _offset_to_position(doc_text, d.fix.start)
        el, ec = _offset_to_position(doc_text, d.fix.end)
        data = {"fix": {"startLine": sl, "startCol": sc, "endLine": el, "endCol": ec, "new": d.fix.new}}
    if d.data:
        # Facts a client needs for a repair the linter cannot make itself - editing another
        # file, or asking the user for a word. Kept beside `fix`, never instead of it.
        data = {**(data or {}), **d.data}
    return lsp.Diagnostic(
        range=lsp.Range(lsp.Position(line0, col0), lsp.Position(line0, end_col)),
        message=d.message,
        severity=lsp.DiagnosticSeverity(_SEVERITY.get(d.severity.value, 2)),
        source="xbsl",
        code=d.rule_id,
        data=data,
    )


def _doc_key(path: Optional[Path], uri: str) -> str:
    """The canonical key of a document - never the uri string itself.

    One file has two spellings: the editor sends `file:///d%3A/...` (the drive colon
    percent-encoded) while the server builds `file:///d:/...`, and on Windows the path is
    case-insensitive besides. Comparing the strings silently never matches, so everything
    keyed per document (the project findings of a file, what has been published, which
    buffers are dirty) is keyed by the normalized path instead.
    """
    return os.path.normcase(str(path)) if path is not None else uri


def _resolve_templates_path(arg: Optional[str], folder: Optional[Path]) -> Optional[Path]:
    """The user's templates file: the explicit --templates, or the CLI default.

    A relative --templates is resolved from the workspace folder. Without the flag the
    server falls back to `.xbsl-templates.json` at the workspace root - the same default
    the CLI uses from its cwd, and the place the panel writes to: what the panel saves,
    the next Ctrl+Space must see.
    """
    if arg:
        p = Path(arg)
        return p if p.is_absolute() else (folder / p if folder else p)
    return folder / templates.DEFAULT_FILE if folder else None


def project_sources(root: Path) -> list[Path]:
    """The files of a whole-project pass: modules, element descriptions, queries, resources.

    The same set the CLI collects (`discover` in cli.py). A set of its own would make one and
    the same finding visible or not depending on who asks - the CLI has been reading the query
    file of a virtual table since 14.08, while the editor kept skipping it.
    """
    return (engine.find_sources(root, "*.xbsl")
            + engine.find_sources(root, "*.yaml")
            + engine.find_sources(root, f"*{engine.QUERY_SUFFIX}")
            + engine.find_resources(root))


def _under(path: Path, folder: Path) -> bool:
    """Whether `path` is `folder` itself or lies inside it, compared as resolved paths."""
    resolved, base = path.resolve(), folder.resolve()
    return resolved == base or base in resolved.parents


def dictionary_sources(root: Path) -> list[Path]:
    """The files of the translation dictionary that serves the project, if it lies outside the root.

    The dictionary sits next to the project or above it - `dictionary.discover` walks up from the
    root, the way `xbsl translate` finds it - so a root narrowed to the project leaves it out of
    `project_sources`. A lint run over the repository reads it, and CI printed the findings of
    `translation/english-shape` on its values while the editor never showed them. The
    whole-project pass runs the file rules over these files: the findings are in the Problems
    panel after the first pass, and a save refreshes them the way it refreshes the project's yaml.

    The project rules do not get them. A project rule that needs the dictionary reads it from disk
    (`conventions/missing-translation` does), and the rules that judge the project by the words of
    its sources leave a dictionary out on their own - it names every method and element without
    using any (`code/unused-method` among them) - so the pass would gain nothing from it.

    A dictionary inside the root is already among the project sources and is not added twice;
    there it reaches the project rules, as it does in the CLI.
    """
    found = translation_dictionary.discover(root)
    if found is None or _under(found, root):
        return []
    if found.is_file():
        return [found]
    return engine.find_sources(found, "*.yaml")


def in_project_scope(path: Path, root: Path) -> bool:
    """Whether a file belongs to the project at `root`: under the root, or in its dictionary.

    The per-file pass asks this of a yaml document when `--project-root` narrowed the root. The
    extension hands the dictionary over by a glob, and a glob also matches the dictionary of
    another project in the same checkout or a copy of the sources under the same relative path;
    only the server knows which dictionary serves this root. A yaml document the project does not
    own would get findings on open and lose them to the next whole-project pass, which publishes
    an empty list over every document it has not read.
    """
    if _under(path, root):
        return True
    found = translation_dictionary.discover(root)
    if found is None:
        return False
    return _under(path, found) if found.is_dir() else path.resolve() == found.resolve()


def _make_server() -> "LanguageServer":
    server = LanguageServer("xbsl-lsp", f"v{__version__}")

    def uri_to_path(uri: str) -> Optional[Path]:
        from pygls import uris

        p = uris.to_fs_path(uri)
        return Path(p) if p else None

    def path_to_uri(path: Path) -> str:
        from pygls import uris

        return uris.from_fs_path(str(path)) or path.as_uri()

    def uri_key(uri: str) -> str:
        return _doc_key(uri_to_path(uri), uri)

    def open_keys() -> set[str]:
        """The keys of the documents open in the editor right now.

        pygls keeps them in its workspace: it adds a document before the open handler runs and
        drops it before the close handler does. The whole-project pass runs in a thread of its
        own, so the map is copied before it is walked.
        """
        documents = getattr(server.workspace, "text_documents", None) or {}
        return {uri_key(uri) for uri in list(documents)}

    def language_of(path: Path) -> str:
        if engine.is_query_file(path):
            return "xbql"
        return "xbsl" if path.suffix.lower() == ".xbsl" else "yaml"

    def rel_posix(path: Path) -> Optional[str]:
        if STATE.root is None:
            return None
        try:
            return path.resolve().relative_to(STATE.root.resolve()).as_posix()
        except ValueError:
            return None

    # --- diagnostics ------------------------------------------------------------------

    def tell_if_stale() -> None:
        """Say once per state that the disk no longer holds what this server runs on.

        The server lives as long as the editor window, the way the MCP server lives as long as
        an agent session, and goes stale the same way (xbsl/freshness.py): `self-update` or a
        pull in an editable checkout replaces the engine under it, an upgrade replaces a
        plugin, a reinstall rewrites the platform data it read, and the findings stop matching
        the CLI and CI without a word. The checks go on - the editor has no answer to refuse
        with - and the user is told by a message and a line of the log. The check costs a
        small file and a stat per call plus a stat per data file read, the fingerprint of the
        sources a couple of milliseconds every few seconds at most.
        """
        try:
            found = freshness.state(sources=True)
        except Exception:  # noqa: BLE001 - the check must never cost the diagnostics
            return
        if found is None:
            return
        told = (found["reason"], found["on_disk"])
        if told in STATE.stale_told:
            return
        STATE.stale_told.add(told)
        text = i18n.t("freshness.editor", state=freshness.describe(found))
        server.show_message_log(text)
        # A message with a button rather than a line naming the command: the click comes back
        # as the answer, and the server asks its client to restart it (`xbsl/restartRequested`,
        # which the extension runs as "XBSL: restart the linter"). A client that knows nothing
        # of the request still shows the message.
        restart = i18n.t("lsp.restart-button")

        def chosen(answer: object) -> None:
            title = answer.get("title") if isinstance(answer, dict) else getattr(answer, "title", None)
            if title == restart:
                server.send_notification("xbsl/restartRequested")

        try:
            server.lsp.send_request(
                lsp.WINDOW_SHOW_MESSAGE_REQUEST,
                lsp.ShowMessageRequestParams(
                    type=lsp.MessageType.Warning, message=text,
                    actions=[lsp.MessageActionItem(title=restart)],
                ),
                callback=chosen,
            )
        except Exception:  # noqa: BLE001 - the plain message still says what to do
            server.show_message(text, lsp.MessageType.Warning)

    def lint_buffer(uri: str) -> None:
        tell_if_stale()
        doc = server.workspace.get_text_document(uri)
        path = uri_to_path(uri)
        if path is None:
            return
        # A standalone query is judged like any other source: the rules that would paint it
        # with syntax errors (the parse of a module, the query rules of a module) step aside
        # by `is_query_file` themselves, and what remains - whitespace, typography, line
        # length - is about the file as text and holds for a query too.
        # Full path, not just the name: findings are matched against baseline entries
        # by it, and structure/xbsl-pair sees the module's real neighbor.
        src = engine.load_text(str(path), doc.source)
        # A narrowed root is the project's boundary for yaml: outside it only the files of the
        # dictionary that serves the project are judged (see in_project_scope). Modules are
        # judged wherever they are opened, as before.
        if (src.kind == "yaml" and STATE.project_root_arg and STATE.root is not None
                and not in_project_scope(path, STATE.root)):
            return
        diags = engine.run_sources([src], select=STATE.select, ignore=STATE.ignore,
                                   enable=STATE.enable, scopes=("file",))
        diags, problem = apply_baseline_file(diags, STATE.baseline)
        if problem:
            server.show_message_log(f"xbsl-lsp: список принятых не применён: {problem}")
        # The project findings of this file survive the per-file pass: they come from the
        # last whole-project run (already baselined there) and are refreshed on save.
        # Their positions may lag behind an edited buffer - that beats losing them.
        diags = diags + STATE.project_diags.get(uri_key(uri), [])
        server.publish_diagnostics(uri, [_to_lsp_diag(d, doc.source) for d in diags])
        STATE.published[uri_key(uri)] = uri

    def schedule_buffer_lint(uri: str) -> None:
        t = STATE.file_timers.pop(uri, None)
        if t:
            t.cancel()
        timer = threading.Timer(FILE_DEBOUNCE_S, lambda: lint_buffer(uri))
        timer.daemon = True
        STATE.file_timers[uri] = timer
        timer.start()

    def build_project_index(progress: Optional[_ProjectProgress] = None) -> bool:
        """Rebuild the navigation index of the project (see indexer.build_index).

        It is built apart from the project lint and BEFORE it: the lint of a whole project
        is an order of magnitude more expensive than the index, and until the index exists
        "find usages" and "go to definition" answer with nothing - which the editor shows
        exactly like "there are no usages", and the feature reads as missing.
        """
        root = STATE.root
        if root is None:
            return False
        if progress is not None:
            progress.update("index", 0, None)
        with STATE.index_lock:
            try:
                built = (indexer.build_index(root, progress=progress.update)
                         if progress is not None else indexer.build_index(root))
                STATE.lookup = IndexLookup(built)
                return True
            except _ProjectCheckCancelled:
                raise
            except Exception as e:  # noqa: BLE001 - the index must not break diagnostics
                server.show_message_log(f"xbsl-lsp: индекс не построен: {e}")
                return False

    def ensure_lookup() -> Optional[IndexLookup]:
        """The index for a navigation request, built here if the background pass has not
        got there yet: an answer that is late beats an answer that is falsely empty."""
        if STATE.lookup is None:
            build_project_index()
        return STATE.lookup

    def project_lint(wait: bool = False, progress: Optional[_ProjectProgress] = None) -> Optional[dict]:
        tell_if_stale()
        root = STATE.root
        if root is None:
            return {"ok": False, "files": 0, "diagnostics": 0,
                    "error": "Project root is not initialized."}
        if progress is not None:
            progress.update("wait", 0, 1)
        if wait and progress is not None:
            while not STATE.project_lock.acquire(timeout=_PROJECT_PROGRESS_INTERVAL):
                progress.update("wait", 0, 1)
        elif not STATE.project_lock.acquire(blocking=wait):
            schedule_project_lint()  # a run is already in progress - retry afterwards
            return None
        try:
            if progress is not None:
                progress.update("wait", 1, 1)
            indexed = build_project_index(progress)  # navigation comes alive before the whole-project lint
            project_paths = project_sources(root)
            if progress is not None:
                progress.update("read", 0, len(project_paths))
            sources = []
            for completed, path in enumerate(project_paths, 1):
                sources.append(engine.load(path))
                if progress is not None:
                    progress.update("read", completed, len(project_paths), str(path))
            hook = {"progress": progress.update} if progress is not None else {}
            diags = engine.run_sources(sources, select=STATE.select, ignore=STATE.ignore,
                                       enable=STATE.enable, **hook)
            # The dictionary gets the file rules alone (see dictionary_sources).
            dictionary_paths = dictionary_sources(root)
            if progress is not None:
                progress.update("dictionary", 0, len(dictionary_paths))
            dictionary = []
            for path in dictionary_paths:
                if progress is not None:
                    progress.check_cancel()
                dictionary.append(engine.load(path))
            hook = {"progress": lambda _phase, completed, total, label: progress.update(
                "dictionary", completed, total, label,
            )} if progress is not None else {}
            diags += engine.run_sources(dictionary, select=STATE.select, ignore=STATE.ignore,
                                        enable=STATE.enable, scopes=("file",), **hook)
            if progress is not None:
                progress.update("publish", 0, None)
            diags, problem = apply_baseline_file(diags, STATE.baseline)
            if problem:
                server.show_message_log(f"xbsl-lsp: список принятых не применён: {problem}")
            # Everything is collected by the canonical key; the uri is carried alongside,
            # because publishing needs a uri and the key is not one.
            by_key: dict[str, list] = {}
            uri_of: dict[str, str] = {}
            texts: dict[str, str] = {}
            project_ids = {r.id for r in engine.RULES if r.scope == "project"}
            project_diags: dict[str, list[Diagnostic]] = {}
            for d in diags:
                p = Path(d.path)
                if not p.is_absolute():
                    p = root / p
                uri = path_to_uri(p)
                key = uri_key(uri)
                uri_of.setdefault(key, uri)
                if key not in texts:
                    try:
                        texts[key] = p.read_text(encoding="utf-8-sig")
                    except OSError:
                        texts[key] = ""
                by_key.setdefault(key, []).append(_to_lsp_diag(d, texts[key]))
                if d.rule_id in project_ids:
                    project_diags.setdefault(key, []).append(d)
            STATE.project_diags = project_diags
            # What this pass can answer for: the files it read, and whatever it found. An open
            # document beyond that - a module opened outside the root, a file of another
            # checkout - got its findings from the per-file pass, and an empty list published
            # from here would wipe them on every save. The key is taken straight from the path:
            # it equals the one a round trip through the uri gives, at a thirtieth of the cost.
            read = {_doc_key(p, "") for p in project_paths + dictionary_paths}
            STATE.pass_read = read
            answered = read | set(by_key)
            still_open = open_keys()
            open_dirty = set(STATE.dirty)

            def stands(key: str) -> bool:
                """Whether the live per-file picture of a document outlasts this pass."""
                return key in open_dirty or (key not in answered and key in still_open)

            targets = [key for key in set(STATE.published) | set(by_key) if not stands(key)]
            if progress is not None:
                progress.update("publish", 0, len(targets))
            for completed, key in enumerate(targets, 1):
                # An open document is answered at the uri the editor itself used.
                document_uri = STATE.published.get(key) or uri_of[key]
                # Record each URI before sending: cancellation or a partial send must not
                # orphan diagnostics that a later pass needs to replace or clear.
                STATE.published[key] = document_uri
                server.publish_diagnostics(document_uri, by_key.get(key, []))
                if not by_key.get(key):
                    STATE.published.pop(key, None)
                if progress is not None:
                    progress.update("publish", completed, len(targets))
            kept = {k: u for k, u in STATE.published.items() if stands(k)}
            STATE.published = {k: STATE.published.get(k) or uri_of[k] for k in by_key} | kept
            result = {"ok": indexed, "files": len(project_paths) + len(dictionary_paths),
                      "diagnostics": len(diags)}
            if not indexed:
                result["error"] = "Project index could not be rebuilt."
            return result
        finally:
            STATE.project_lock.release()

    def schedule_project_lint() -> None:
        if STATE.project_timer:
            STATE.project_timer.cancel()
        timer = threading.Timer(PROJECT_DEBOUNCE_S, lambda: threading.Thread(target=project_lint, daemon=True).start())
        timer.daemon = True
        STATE.project_timer = timer
        timer.start()

    # --- lifecycle ----------------------------------------------------------------------
    # initialize is reserved by pygls; the server takes its parameters from the launch
    # arguments, and the workspace folder - from server.workspace after the handshake.

    @server.feature(lsp.INITIALIZED)
    def _initialized(_params: lsp.InitializedParams) -> None:
        # Окружение называется в журнале сразу: два сервера с разъехавшимися
        # надстройками отвечают на одном файле по-разному, и без этой строки
        # расхождение искали раскопками по site-packages обоих окружений.
        server.show_message_log(f"xbsl-lsp v{__version__}: {environment.note()}")
        folder: Optional[Path] = None
        ws = server.workspace
        if ws is not None:
            if ws.folders:
                first = next(iter(ws.folders.values()))
                folder = uri_to_path(first.uri)
            elif ws.root_path:
                folder = Path(ws.root_path)
        if STATE.project_root_arg:
            p = Path(STATE.project_root_arg)
            STATE.root = p if p.is_absolute() else (folder / p if folder else p)
        else:
            STATE.root = folder
        if STATE.baseline_arg:
            # A relative path is resolved from the workspace folder (not the source root):
            # the baseline lives at the repository root, as CI sees it.
            b = Path(STATE.baseline_arg)
            STATE.baseline = b if b.is_absolute() else (folder / b if folder else b)
        STATE.templates_path = _resolve_templates_path(STATE.templates_arg, folder)
        load_templates()
        schedule_project_lint()  # the pass starts with the index, so navigation comes alive first

    def load_templates() -> None:
        """The builtin set plus the user's file, if it has one.

        A broken user file must not cost the author the builtin templates - it is reported
        and skipped, exactly as a broken baseline is.
        """
        STATE.templates = templates.load_builtin()
        path = STATE.templates_path
        if path is None or not path.exists():
            return
        try:
            STATE.templates = templates.merge(STATE.templates, templates.load_file(path))
        except (TemplateError, OSError, UnicodeDecodeError) as e:
            server.show_message_log(f"xbsl-lsp: шаблоны не загружены: {e}")

    @server.feature(lsp.TEXT_DOCUMENT_DID_OPEN)
    def _did_open(params: lsp.DidOpenTextDocumentParams) -> None:
        schedule_buffer_lint(params.text_document.uri)

    @server.feature(lsp.TEXT_DOCUMENT_DID_CHANGE)
    def _did_change(params: lsp.DidChangeTextDocumentParams) -> None:
        STATE.dirty.add(uri_key(params.text_document.uri))
        schedule_buffer_lint(params.text_document.uri)

    @server.feature(lsp.TEXT_DOCUMENT_DID_SAVE)
    def _did_save(params: lsp.DidSaveTextDocumentParams) -> None:
        STATE.dirty.discard(uri_key(params.text_document.uri))
        schedule_project_lint()

    @server.feature(lsp.TEXT_DOCUMENT_DID_CLOSE)
    def _did_close(params: lsp.DidCloseTextDocumentParams) -> None:
        uri = params.text_document.uri
        key = uri_key(uri)
        STATE.dirty.discard(key)
        # A check still waiting out the typing pause would read the file from disk and publish
        # findings for a document nobody has open.
        timer = STATE.file_timers.pop(uri, None)
        if timer:
            timer.cancel()
        # The findings of a document the whole-project pass does not read came from the per-file
        # pass alone, and nothing refreshes them once the document is closed. Before the first
        # pass the server cannot tell which documents those are; that pass clears them, because
        # the document is no longer open.
        read = STATE.pass_read
        if read is not None and key not in read and key in STATE.published:
            server.publish_diagnostics(STATE.published.pop(key), [])

    @server.feature("xbsl/relint")
    def _relint(params: object = None) -> dict:
        # The client changed external state (wrote an exclusion to the baseline) - re-read:
        # a project run plus the buffer the exclusion came from (its diagnostics live separately).
        uri = _param(params, "uri")
        if uri:
            schedule_buffer_lint(str(uri))
        schedule_project_lint()
        return {"ok": True}

    @server.feature("xbsl/reindexProject")
    @server.thread()
    def _reindex_project(params: object = None) -> dict:
        """Await a fresh index and full project check, with optional client work-done progress."""
        timer = STATE.project_timer
        if timer is not None:
            timer.cancel()
            STATE.project_timer = None
        token = _param(params, "workDoneToken")
        progress = _ProjectProgress(server, token) if type(token) in (int, str) else None
        result = None
        try:
            result = project_lint(wait=True, progress=progress)
        except _ProjectCheckCancelled as exc:
            result = {"ok": False, "canceled": True, "files": 0, "diagnostics": 0, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - report a failed check to the waiting client
            server.show_message_log(f"xbsl-lsp: project check failed: {exc}")
            result = {"ok": False, "files": 0, "diagnostics": 0, "error": str(exc)}
        finally:
            if progress is not None:
                progress.finish(result)
        return result

    # --- navigation --------------------------------------------------------------------

    def nav_query(uri: str, position: lsp.Position) -> Optional[dict]:
        return nav_query_at(uri, position.line, position.character)

    def nav_query_at(uri: str, line: int, character: int) -> Optional[dict]:
        """The navigation core's question, from plain coordinates: the custom requests of the
        documentation carry the line and the character as numbers, not as an lsp.Position."""
        path = uri_to_path(uri)
        if path is None:
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        if line >= len(lines):
            return None
        return {
            "language_id": language_of(path),
            "line_text": lines[line].rstrip("\r"),
            "character": character,
            "file_stem": path.stem,
            "file_path": rel_posix(path),
        }

    @server.feature(lsp.TEXT_DOCUMENT_DEFINITION)
    def _definition(params: lsp.DefinitionParams) -> Optional[lsp.Location]:
        q = nav_query(params.text_document.uri, params.position)
        lookup = ensure_lookup()
        if q is None or lookup is None or STATE.root is None:
            return None
        target = resolve_definition(lookup, **q)
        if not target:
            return None
        rel, line = target
        pos = lsp.Position(max(0, line - 1), 0)
        return lsp.Location(uri=path_to_uri(STATE.root / rel), range=lsp.Range(pos, pos))

    @server.feature(lsp.TEXT_DOCUMENT_REFERENCES)
    def _references(params: lsp.ReferenceParams) -> Optional[list[lsp.Location]]:
        q = nav_query(params.text_document.uri, params.position)
        lookup = ensure_lookup()
        if q is None or lookup is None or STATE.root is None:
            return None
        ctx = getattr(params, "context", None)
        include_declaration = bool(getattr(ctx, "include_declaration", False)) if ctx else False
        locs = resolve_references(lookup, include_declaration=include_declaration, **q)
        result = [
            lsp.Location(
                uri=path_to_uri(STATE.root / rel),
                range=lsp.Range(
                    lsp.Position(max(0, line - 1), max(0, col)),
                    lsp.Position(max(0, line - 1), max(0, col + length)),
                ),
            )
            for rel, line, col, length in locs
        ]
        return result or None

    def _own_module_returns(path) -> dict[str, str]:
        """{method: return type} of the module the file holds - the target of a bare call."""
        if STATE.lookup is None:
            return {}
        module = path.name[: -len(".xbsl")] if path.name.endswith(".xbsl") else path.stem
        return {
            m["name"]: (m.get("returns_written") or m["returns"])
            for m in STATE.lookup.methods_by_module(module)
            if m.get("returns")
        }

    def _own_type_properties(path) -> dict[str, str]:
        """{property: its written type} of the type the module extends.

        In `Товары.Объект.xbsl` a bare `Состав` is a member of `Товары.Объект`, not a variable:
        the module extends that type, and its data is addressed by name. Without this a loop over
        a tabular section of one's own object had no element type, and the dot after a bare
        attribute name answered nothing.
        """
        if STATE.lookup is None:
            return {}
        stem = path.name[: -len(".xbsl")] if path.name.endswith(".xbsl") else path.stem
        record = STATE.lookup.struct_by_name(stem)
        types = dict((record or {}).get("property_types") or {})
        # The members the type INHERITS answer to a bare name too, and they are the ones a form
        # module writes most: `Записать.Выполнить()` is the standard command of the object form
        # its yaml declares under `Inherits`. Own attributes win over inherited ones.
        base = (record or {}).get("base")
        if isinstance(base, str) and base:
            try:
                catalog = dataset.load_json("stdlib.json")
            except Exception:  # noqa: BLE001 - no data, own attributes only
                catalog = {}
            known = set(catalog.get("names") or ())
            # A member whose type the catalogue states by a TYPE PARAMETER of the owner
            # (`ObjectForm.Object` answers `ObjectType`) names nothing until the argument is
            # put in - and putting the parameter's own name in place of a type is worse than
            # silence: it shadowed the path that used to answer for such a member. A union
            # (`Auto|Number`) is no single type either, and its head would be read as `Auto`.
            for name, written in ((catalog.get("member_types") or {}).get(base) or {}).items():
                if not written or "|" in written:
                    continue
                if dataset.member_type_head(written) not in known:
                    continue
                types.setdefault(name, written)
        # The data of an object form answers to a bare name too, and it is the base type that
        # names it - by its argument, which the index keeps written out.
        pair = STATE.lookup.form_data_object(stem)
        if pair:
            types.setdefault(*pair)
        return {str(name): str(written) for name, written in types.items() if written}

    def _inference_inputs() -> tuple[dict, dict, set]:
        """(stdlib members, return-type catalogue, static roots) for the type inference.

        The catalogue joins the platform (`member_types` of the dataset) with the PROJECT:
        a module is a static root just like a stdlib type, and its methods' return types come
        from the index. Without the project half `val P = Module.Method()` stays untyped and
        the dot after `P` offers nothing.
        """
        try:
            catalog = dataset.load_json("stdlib.json")
        except Exception:  # noqa: BLE001 - a missing dataset must not break the editor
            catalog = {}
        members = {
            **(catalog.get("type_members") or {}),
            **(catalog.get("facet_members") or {}),
        }
        returns = dict(catalog.get("member_types") or {})
        roots = set(members)
        if STATE.lookup is not None:
            project = STATE.lookup.method_returns()
            for module, by_name in project.items():
                returns[module] = {**returns.get(module, {}), **by_name}
            roots |= set(project)
        return members, returns, roots

    def _doc_item(entry: dict, line: int) -> lsp.CompletionItem:
        """A completion item of a documentation comment: it replaces its own range."""
        start, end = entry["range"]
        kinds = {"keyword": lsp.CompletionItemKind.Keyword, "field": lsp.CompletionItemKind.Field,
                 "snippet": lsp.CompletionItemKind.Snippet}
        return lsp.CompletionItem(
            label=entry["label"],
            kind=kinds.get(entry["kind"], lsp.CompletionItemKind.Text),
            detail=entry["detail"] or None,
            sort_text=entry["sort"],
            filter_text=entry.get("filter") or entry["label"],
            text_edit=lsp.TextEdit(
                range=lsp.Range(start=lsp.Position(line=line, character=start),
                                end=lsp.Position(line=line, character=end)),
                new_text=entry["new_text"],
            ),
            insert_text_format=lsp.InsertTextFormat.Snippet if entry["snippet"] else None,
        )

    def _doc_markup(doc: Optional[str]) -> Optional[lsp.MarkupContent]:
        """The documentation comment of a project method for its completion item."""
        if not doc:
            return None
        return lsp.MarkupContent(kind=lsp.MarkupKind.Markdown, value=lsp_doc.doc_markdown(doc))

    @server.feature(
        lsp.TEXT_DOCUMENT_COMPLETION,
        lsp.CompletionOptions(trigger_characters=[".", ":", "@", "/"], resolve_provider=True),
    )
    def _completion(params: lsp.CompletionParams) -> Optional[lsp.CompletionList]:
        # Everything project-specific - the objects, their fields, the tables of a query -
        # comes from the index, so a request arriving before the background pass builds it
        # here rather than answering with the templates alone (the same reasoning as
        # ensure_lookup for navigation). Outside a project there is nothing to build: an
        # absent index degrades to an empty one, and the templates still answer.
        lookup = ensure_lookup() or IndexLookup({})
        uri = params.text_document.uri
        path = uri_to_path(uri)
        if path is None:
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        if params.position.line >= len(lines):
            return None
        # Inside a `///` line the documentation comment answers alone: the tag words, the
        # parameters of the method below, the template of a block (lsp_doc). On an empty line
        # above a declaration the template joins the items of the code. `@` and `/` open a
        # tag or a block and nothing else: typed in the code, they ask for nothing.
        doc_entries: list[dict] = []
        if language_of(path) == "xbsl":
            try:
                doc_entries, exclusive = lsp_doc.doc_completions(
                    doc.source, path.name, params.position.line, params.position.character)
            except Exception:  # noqa: BLE001 - completion must not fail because of parsing
                doc_entries, exclusive = [], False
            if exclusive:
                return lsp.CompletionList(is_incomplete=False, items=[
                    _doc_item(e, params.position.line) for e in doc_entries])
        trigger = getattr(getattr(params, "context", None), "trigger_character", None)
        if trigger in ("@", "/"):
            return None
        prefix = lines[params.position.line][: params.position.character]
        # The cursor context is parsed by the lexer, not by text: keywords are bilingual.
        # Inside a Запрос{...} block (canonical QUERY) - table fields; local variable types
        # (canonical VAR/NEW) give the members of their type after the dot.
        offset = sum(len(lines[k]) + 1 for k in range(params.position.line)) + params.position.character
        try:
            catalog = dataset.load_json("stdlib.json")
        except Exception:  # noqa: BLE001 - the dataset may have failed to load, do not break completion
            catalog = {}
        # Entity facets (Пользователи.Объект) complete like any other type; method
        # returns feed the chain-type inference of variables and dotted calls - of the
        # platform and of the project's own modules alike.
        stdlib_members, returns, static_roots = _inference_inputs()
        # The components of THIS form are a chain root of their own - `Components.Table.Source`
        # is how a form module reaches its data - and the catalogue shape of a root
        # ({owner: {member: result type}}) fits them exactly, with the component name as the
        # member and its declared type as the result. Per file, because the set of components
        # belongs to the form the file pairs with.
        components = {
            c["name"]: c["type"]
            for c in lookup.components_by_form(path.stem)
            if c.get("name") and c.get("type")
        }
        if components:
            returns = {**returns, COMPONENTS_ROOT: components}
            static_roots = static_roots | {COMPONENTS_ROOT}
        try:
            src = engine.load_text(path.name, doc.source)
            in_query = any(a <= offset < b for a, b in query_ranges(src))
            query_tables = query_aliases(src, offset) if in_query else {}
            # The methods of THIS module: a call with no qualifier is how a module calls its
            # own code, and it is the most common initializer there is.
            own_returns = _own_module_returns(path)
            # The written types of the locals travel along: a generic member names its result by
            # the owner's type parameter, and only the arguments the code wrote resolve it.
            var_written: dict[str, str] = {}
            own_properties = _own_type_properties(path)
            local_vars = local_var_types(
                src, offset, returns=returns, static_roots=static_roots,
                own_returns=own_returns, written_out=var_written,
                own_properties=own_properties,
            )
            query_rows = query_row_columns(src, offset)
            # `ЗапросКБД.Выполнить().` or `Список.НастройкиСервисов.` - the dot continues
            # a chain, the inferred chain type gives the members (the identifier-before-dot
            # path resolves one link only). Not inside Запрос{...}: there a dotted name is
            # a table reference and belongs to the query paths.
            # `новый Тип(` around the cursor: there the author writes argument NAMES.
            ctor_type = None if in_query else enclosing_constructor(src, offset)
            expr_type = None
            if not in_query and CHAIN_TAIL_RE.search(prefix):
                expr_type = chain_type_at(
                    src, offset, var_types=local_vars,
                    returns=returns, static_roots=static_roots,
                    own_returns=own_returns, var_written=var_written,
                )
        except Exception:  # noqa: BLE001 - completion must not fail because of parsing
            in_query, query_tables, local_vars, query_rows = False, {}, {}, {}
            var_written = {}
            expr_type = ctor_type = None
        project_language = _project_language(str(STATE.root) if STATE.root else None)
        entries = resolve_completions(
            lookup,
            language_id=language_of(path),
            line_prefix=prefix,
            file_stem=path.stem,
            in_query=in_query,
            stdlib_members=stdlib_members,
            # The full name catalog, not just the types that have members: a component type
            # without a member page (`АвтоматическаяГруппа`) is still a valid `Тип:` value.
            stdlib_names=catalog.get("names") or [],
            stdlib_globals=catalog.get("globals") or [],
            local_vars=local_vars,
            query_tables=query_tables,
            query_rows=query_rows,
            expr_type=expr_type,
            ctor_type=ctor_type,
            templates=STATE.templates,
            project_language=project_language,
        )
        if entries is None and not doc_entries:
            return None
        items = [_doc_item(e, params.position.line) for e in doc_entries] + [
            lsp.CompletionItem(
                label=e["label"],
                kind=lsp.CompletionItemKind(_COMPLETION_KINDS.get(e["kind"], 1)),
                detail=e.get("detail"),
                documentation=_doc_markup(e.get("doc")),
                data=e.get("data"),
                insert_text=e.get("snippet"),
                insert_text_format=lsp.InsertTextFormat.Snippet if e.get("snippet") else None,
                sort_text=_sort_text(e, project_language),
            )
            for e in entries or ()
        ]
        return lsp.CompletionList(is_incomplete=False, items=items)

    @server.feature(lsp.COMPLETION_ITEM_RESOLVE)
    def _completion_resolve(item: lsp.CompletionItem) -> lsp.CompletionItem:
        """Read documentation only for the completion item the client selects."""
        if item.documentation is None:
            try:
                from xbsl import completion_docs

                text = completion_docs.resolve(item.data)
                if text:
                    item.documentation = lsp.MarkupContent(
                        kind=lsp.MarkupKind.Markdown, value=text,
                    )
            except Exception:  # noqa: BLE001 - a missing document must not break completion
                pass
        return item

    def _variable_type(params: object) -> Optional[tuple[str, str]]:
        """(variable name, inferred type) for a local variable under the cursor, or None."""
        uri = _param(params, "uri") or getattr(getattr(params, "text_document", None), "uri", None)
        pos = _param(params, "position")
        if pos is None:
            pos = getattr(params, "position", None)
        if not uri or pos is None:
            return None
        path = uri_to_path(uri)
        if path is None or language_of(path) != "xbsl":
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        line_no = int(_param(pos, "line", getattr(pos, "line", 0)) or 0)
        char = int(_param(pos, "character", getattr(pos, "character", 0)) or 0)
        if line_no >= len(lines):
            return None
        line = lines[line_no]
        m = next(
            (m for m in re.finditer(r"[\wА-Яа-яЁё]+", line) if m.start() <= char <= m.end()),
            None,
        )
        if m is None:
            return None
        word = m.group(0)
        offset = sum(len(lines[k]) + 1 for k in range(line_no)) + m.end()
        try:
            _members, returns, static_roots = _inference_inputs()
            src = engine.load_text(path.name, doc.source)
            local_vars = local_var_types(
                src, offset, returns=returns, static_roots=static_roots,
            )
        except Exception:  # noqa: BLE001 - hover must not fail because of parsing
            return None
        var_type = local_vars.get(word)
        if var_type is None:
            return None
        return word, var_type

    def _variable_hover(params: lsp.HoverParams) -> Optional[str]:
        """The inferred type of a local variable under the cursor (`Ответ: ОтветHttp`)."""
        hit = _variable_type(params)
        if hit is None:
            return None
        word, var_type = hit
        return f"**{word}: {var_type}**\n\nлокальная переменная"

    def _module_constant(params: object) -> Optional[tuple[str, Optional[str], str]]:
        """Name, type and documentation of a module constant at the current buffer position."""
        from xbsl import lexer, parser, typeinfer

        uri = _param(params, "uri") or getattr(getattr(params, "text_document", None), "uri", None)
        pos = _param(params, "position")
        if not uri or pos is None:
            return None
        path = uri_to_path(uri)
        if path is None or language_of(path) != "xbsl":
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        line_no = int(_param(pos, "line", 0) or 0)
        char = int(_param(pos, "character", 0) or 0)
        if not 0 <= line_no < len(lines):
            return None
        line = lines[line_no]
        match = next(
            (m for m in re.finditer(r"[\wА-Яа-яЁё]+", line) if m.start() <= char <= m.end()),
            None,
        )
        if match is None or line[:match.start()].rstrip().endswith((".", "::")):
            return None
        word = match.group(0)
        start = sum(len(lines[k]) + 1 for k in range(line_no)) + match.start()
        try:
            src = engine.load_text(path.name, doc.source)
            toks = lexer.tokens(src)
            if not any(t.kind == "IDENT" and t.start == start and t.value == word for t in toks):
                return None
            code_toks = [t for t in toks if t.kind != "COMMENT"]
            if not any(
                left.kind == "KEYWORD" and left.canonical == "CONST"
                and right.kind == "IDENT" and right.value == word
                for left, right in zip(code_toks, code_toks[1:])
            ):
                return None
            typing = typeinfer.file_typing(src)
            if typing is None:
                return None
            field = next(
                (m for m in typing.tree.members
                 if isinstance(m, parser.ObjectField) and m.kind == "CONST" and m.name == word),
                None,
            )
            if field is None:
                return None
            # A method-wide declaration must not fall through to a module name when its type
            # is unknown or its block is not visible at this position.
            method = next(
                (n for n in typeinfer.walk_nodes(typing.tree)
                 if isinstance(n, parser.Method) and n.start <= start < n.end),
                None,
            )
            if method is not None:
                for node in typeinfer.walk_nodes(method):
                    if isinstance(node, (parser.Param, parser.VarDecl)) and node.name == word:
                        return None
                    if isinstance(node, (parser.ForEach, parser.ForTo)) and node.var == word:
                        return None
                    if isinstance(node, parser.Try) and any(
                        name == word for name, _type, _body in node.catches
                    ):
                        return None
            for member in typing.tree.members:
                if isinstance(member, parser.Structure) and member.start <= start < member.end:
                    if any(isinstance(n, parser.ObjectField) and n.name == word
                           for n in member.members):
                        return None
            var_type = field.type.text if field.type is not None else None
            if var_type is None:
                typing.typer._prepare(typing.tree)
                got = typing.typer.outer_name(word, None)
                var_type = got.text() if isinstance(got, typeinfer.TypeSet) else None
            index = next(
                i for i, tok in enumerate(toks)
                if tok.kind == "KEYWORD" and tok.canonical == "CONST"
                and field.start <= tok.start < field.end
            )
            comment = indexer._doc_above(toks, index, [a.name for a in field.annotations])
            return word, var_type, comment
        except Exception:  # noqa: BLE001 - hover must not fail because of parsing
            return None

    def _module_constant_hover(params: lsp.HoverParams) -> Optional[str]:
        """The declared or inferred type and documentation of a module constant."""
        hit = _module_constant(params)
        if hit is None:
            return None
        word, var_type, comment = hit
        signature = f"{word}: {var_type}" if var_type else word
        text = f"**{signature}**\n\nконстанта модуля"
        if comment:
            text += "\n\n" + lsp_doc.doc_markdown(comment)
        return text

    def _member_hover(params: lsp.HoverParams) -> Optional[str]:
        """Hover over a member of a PLATFORM type - `JsonSerialization.WriteObject`,
        `Response.StatusCode`, `AccessContext.Privileged`.

        The project index knows nothing about these, so the navigation core answers nothing:
        the owner is whatever the chain to the left of the dot evaluates to (a variable's
        inferred type or a type used statically), and the card is built from the dataset.
        """
        uri = params.text_document.uri
        path = uri_to_path(uri)
        if path is None or language_of(path) != "xbsl":
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        if params.position.line >= len(lines):
            return None
        line_text = lines[params.position.line].rstrip("\r")
        word = _word_at(line_text, params.position.character)
        if not word:
            return None
        start = max(0, min(params.position.character, len(line_text)))
        while start > 0 and (line_text[start - 1].isalnum() or line_text[start - 1] == "_"):
            start -= 1
        if start < 1 or line_text[start - 1] != ".":
            return None
        offset = sum(len(lines[k]) + 1 for k in range(params.position.line)) + start
        try:
            members, returns, static_roots = _inference_inputs()
            src = engine.load_text(path.name, doc.source)
            local_vars = local_var_types(
                src, offset, returns=returns, static_roots=static_roots,
            )
            owner = chain_type_at(
                src, offset, var_types=local_vars,
                returns=returns, static_roots=static_roots,
            )
        except Exception:  # noqa: BLE001 - hover must not fail because of parsing
            return None
        try:
            signatures = dataset.load_json("stdlib.json").get("member_signatures") or {}
        except Exception:  # noqa: BLE001 - a card without parameters beats no card at all
            signatures = {}
        return stdlib_member_hover(
            owner or "", word,
            stdlib_members=members, member_types=returns, member_signatures=signatures,
        )

    def _global_hover(params: lsp.HoverParams) -> Optional[str]:
        """Hover over a name of the platform's GLOBAL catalog - `Сообщить`, `Макс`, `КлиентHttp`.

        Last in the chain and deliberately so: a project name of the same spelling, a local
        variable and a member all answer first. A word with a dot before it is a member and
        is left to `_member_hover` - otherwise an unknown member of a known type would be
        described as a global function of the same name.
        """
        uri = params.text_document.uri
        path = uri_to_path(uri)
        if path is None or language_of(path) != "xbsl":
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        if params.position.line >= len(lines):
            return None
        line_text = lines[params.position.line].rstrip("\r")
        word = _word_at(line_text, params.position.character)
        if not word:
            return None
        start = max(0, min(params.position.character, len(line_text)))
        while start > 0 and (line_text[start - 1].isalnum() or line_text[start - 1] == "_"):
            start -= 1
        if start > 0 and line_text[start - 1] == ".":
            return None
        try:
            catalog = dataset.load_json("stdlib.json")
        except Exception:  # noqa: BLE001 - a missing dataset must not break the hover
            return None
        members, _returns, _roots = _inference_inputs()
        return stdlib_global_hover(
            word,
            stdlib_globals=catalog.get("globals"),
            availability=catalog.get("global_availability"),
            stdlib_members=members,
        )

    def _hover_type_root(params: object) -> Optional[str]:
        """The stdlib type root to document for the hover target: a local variable's inferred type,
        or the TYPE of a component member (Компоненты.ФлажокЗапрещенВход -> Флажок). The doc link in
        the hover then points at that type. None when the target has no documented type."""
        hit = _variable_type(params)
        if hit is not None:
            return re.split(r"[<?]", hit[1], maxsplit=1)[0].strip() or None
        uri = _param(params, "uri")
        pos = _param(params, "position")
        if not uri or pos is None or STATE.lookup is None:
            return None
        path = uri_to_path(uri)
        if path is None or language_of(path) != "xbsl":
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        line_no = int(_param(pos, "line", 0) or 0)
        char = int(_param(pos, "character", 0) or 0)
        if line_no >= len(lines):
            return None
        hit2 = chain_at(lines[line_no].rstrip("\r"), char)
        if not hit2:
            return None
        parts, at = hit2
        if at == 1 and parts[0] == "Компоненты":
            comp = STATE.lookup.component(path.stem, parts[1])
            ctype = comp.get("type") if comp else None
            if ctype:
                return re.split(r"[<?]", ctype, maxsplit=1)[0].strip() or None
        return None

    @server.feature(lsp.TEXT_DOCUMENT_HOVER)
    def _hover(params: lsp.HoverParams) -> Optional[lsp.Hover]:
        q = nav_query(params.text_document.uri, params.position)
        lookup = ensure_lookup()
        if q is None or lookup is None:
            return None
        text = (
            _module_constant_hover(params)
            or resolve_hover(lookup, **q)
            or _variable_hover(params)
            or _member_hover(params)
            or _global_hover(params)
        )
        if not text:
            return None
        return lsp.Hover(contents=lsp.MarkupContent(kind=lsp.MarkupKind.Markdown, value=text))

    @server.feature(
        lsp.TEXT_DOCUMENT_SIGNATURE_HELP,
        lsp.SignatureHelpOptions(trigger_characters=["(", ","], retrigger_characters=[","]),
    )
    def _signature_help(params: lsp.SignatureHelpParams) -> Optional[lsp.SignatureHelp]:
        # The call of a project method under the cursor: its signature, and for the argument
        # being written the text of its `@параметр` tag (lsp_doc).
        uri = params.text_document.uri
        path = uri_to_path(uri)
        if path is None or language_of(path) != "xbsl":
            return None
        lookup = ensure_lookup()
        if lookup is None:
            return None
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        line = params.position.line
        if line >= len(lines):
            return None
        prefix = "\n".join(lines[:line] + [lines[line][: params.position.character]])
        try:
            found = lsp_doc.signature_help(lookup, prefix, path.stem, rel_posix(path))
        except Exception:  # noqa: BLE001 - the signature help must not fail because of parsing
            return None
        if not found:
            return None

        def markup(text: str) -> Optional[lsp.MarkupContent]:
            return lsp.MarkupContent(kind=lsp.MarkupKind.Markdown, value=text) if text else None

        signature = lsp.SignatureInformation(
            label=found["label"],
            documentation=markup(found["documentation"]),
            parameters=[
                lsp.ParameterInformation(label=(p["label"][0], p["label"][1]),
                                         documentation=markup(p["documentation"]))
                for p in found["parameters"]
            ],
        )
        return lsp.SignatureHelp(signatures=[signature], active_signature=0,
                                 active_parameter=found["active"])

    @server.feature("xbsl/hoverDoc")
    def _hover_doc(params: object) -> dict:
        # The documentation page to show in the hover of a symbol whose type is known: a
        # type/member name directly under the cursor, or the ROOT of a local variable's inferred
        # type (`Ответ: ОтветHttp` -> ОтветHttp). Answers {pageId, symbol, summary} - the one
        # sentence that opens the page, so the hover says WHAT the type is before offering to
        # read about it. {"pageId": null} when no page exists. The client turns pageId into a
        # trusted command link (a server MarkupContent link is untrusted and would not be
        # clickable).
        def answer(pid: str, name: str, anchor: str = "") -> dict:
            try:
                text = docs.summary(pid)
            except Exception:  # noqa: BLE001 - a missing summary must not lose the link
                text = ""
            return {"pageId": pid, "symbol": name, "summary": text, "anchor": anchor}

        try:
            uri = _param(params, "uri")
            pos = _param(params, "position")
            if uri and pos is not None:
                name, member, _query = docs_symbol_at(
                    uri, int(_param(pos, "line", 0) or 0), int(_param(pos, "character", 0) or 0)
                )
                # The member's own block before the page of its type: `Response.StatusCode`
                # used to be described by the opening sentence of HttpResponse, which says
                # what the TYPE is - the member's signature and meaning were a page away.
                found = docs.member_doc(member) if member else {}
                if found and not found.get("owners"):
                    return {"pageId": found["page"]["id"], "symbol": found["member"],
                            "summary": docs.summarize(found["block"], 300),
                            "anchor": found["anchor"]}
                if name:
                    pid = docs.for_symbol(name)
                    if pid:
                        return answer(pid, name)
            root = _hover_type_root(params)
            if root:
                pid = docs.for_symbol(root)
                if pid:
                    return answer(pid, root)
        except Exception:  # noqa: BLE001 - the hover must never fail
            return {"pageId": None, "symbol": None}
        return {"pageId": None, "symbol": None}

    # --- code actions (quick fixes from fix) --------------------------------------------

    @server.feature(lsp.TEXT_DOCUMENT_CODE_ACTION)
    def _code_action(params: lsp.CodeActionParams) -> Optional[list[lsp.CodeAction]]:
        actions: list[lsp.CodeAction] = []
        for d in params.context.diagnostics:
            fix = (d.data or {}).get("fix") if isinstance(d.data, dict) else None
            if not fix:
                continue
            edit = lsp.TextEdit(
                range=lsp.Range(
                    lsp.Position(fix["startLine"], fix["startCol"]),
                    lsp.Position(fix["endLine"], fix["endCol"]),
                ),
                new_text=fix["new"],
            )
            title = f"Fix: {d.code}" if i18n.current_lang() == "en" else f"Исправить: {d.code}"
            actions.append(
                lsp.CodeAction(
                    title=title,
                    kind=lsp.CodeActionKind.QuickFix,
                    diagnostics=[d],
                    edit=lsp.WorkspaceEdit(changes={params.text_document.uri: [edit]}),
                )
            )
        return actions or None

    # --- documentation (the extension's help panel is a thin client of these methods) -----

    def docs_symbol_at(uri: str, line: int, character: int) -> tuple[Optional[str], str, str]:
        """(name for exact resolution, MEMBER name, query for candidates) at the cursor position.

        The name is the local variable's type or the word under the cursor. The member is the
        word as a member of a type - qualified with the receiver's type when there is one
        (`Ответ.КодСтатуса` -> "ОтветHttp.КодСтатуса"), bare otherwise - and it is what
        `docs.member_doc` resolves to the block of documentation the member owns. The query is
        extended with the receiver before the dot (`Задание.Настроить` -> "Задание Настроить")
        so that candidates are ranked by the right type rather than by a random guide topic.
        """
        path = uri_to_path(uri)
        if path is None:
            return None, "", ""
        doc = server.workspace.get_text_document(uri)
        lines = doc.source.split("\n")
        if line >= len(lines):
            return None, "", ""
        line_text = lines[line].rstrip("\r")
        word = _word_at(line_text, character)
        if not word:
            return None, "", ""
        n = len(line_text)
        start = max(0, min(character, n))
        while start > 0 and (line_text[start - 1].isalnum() or line_text[start - 1] == "_"):
            start -= 1
        query = word
        receiver = ""
        if start >= 1 and line_text[start - 1] == ".":
            receiver = _word_at(line_text, start - 1)
            if receiver and receiver != word:
                query = f"{receiver} {word}"
            else:
                receiver = ""
        if _project_declares(uri, line, character):
            # A name the PROJECT declares is not described by a platform member of the same
            # spelling. The main hover already answers such a position with the project's own
            # card - a method, an object, a component - and the documentation block was then
            # put UNDER it, so a module's own `Write` came with the platform's `Write`
            # explained beneath. Candidates by the query are still offered: the word may
            # genuinely have a page, it is simply not the answer to "what is this name here".
            return None, "", query
        offset = sum(len(lines[k]) + 1 for k in range(line)) + character
        try:
            src = engine.load_text(path.name, doc.source)
            _members, returns, static_roots = _inference_inputs()
            local_vars = local_var_types(
                src, offset, returns=returns, static_roots=static_roots,
            )
            var_type = local_vars.get(word)
            if var_type is None and (
                word in local_var_names(src, offset) or word in pair_yaml_names(path)
            ):
                # A declared variable with an uninferred type, or a name of the paired yaml
                # (a form data attribute, a component): the word must not be documented as
                # a same-named stdlib type or member - candidates by the query are still offered.
                return None, "", query
            if var_type is None and receiver:
                # A MEMBER after a dot: the block that documents it lives on the page of the
                # type that DECLARES it, and the receiver (a variable's type or a type used
                # statically) says which type to start from. Without the qualifier a member
                # several types declare could not be told apart, and the bare page would land
                # on whatever carries that qualifier (`Add` -> a topic about breakpoints).
                recv_type = local_vars.get(receiver) or (
                    receiver if receiver in static_roots else None
                )
                member = f"{recv_type}.{word}" if recv_type else word
                return recv_type, member, query
        except Exception:  # noqa: BLE001 - parsing must not break the request
            var_type = None
        # A word with a known type documents that type; a bare word may still be a member of
        # one (a method name written without a receiver, a name inside a comment).
        return (var_type or word), ("" if var_type else word), query

    def _project_declares(uri: str, line: int, character: int) -> bool:
        """Whether the project's own index answers for this position.

        The gate is the navigation core itself rather than a second list of what counts as a
        project name: whatever the main hover answers with - an object, a method of the module,
        a component of the form, a tabular section, a value of an enumeration - is by
        definition the project's answer, and the two cannot drift apart.
        """
        question = nav_query_at(uri, line, character)
        lookup = ensure_lookup()
        if question is None or lookup is None:
            return False
        try:
            return bool(resolve_hover(lookup, **question))
        except Exception:  # noqa: BLE001 - the documentation request must never fail
            return False

    @server.feature("xbsl/templatesReload")
    def _templates_reload(_params: object = None) -> dict:
        # The panel wrote the user's file - re-read it, so the next Ctrl+Space already offers
        # the edited template (a restart of the server would lose the built index with it).
        load_templates()
        return {"ok": True, "count": len(STATE.templates)}

    @server.feature("xbsl/ciStatus")
    def _ci_status(_params: object = None) -> dict:
        """Which rule set this server judges by - the job's, or the settings' own.

        Asked by the editor for its status bar. The settings say what was REQUESTED; only
        the server knows what came of it, because a pipeline file that is not there leaves
        it judging by the settings while the reader goes on believing the panel and the
        merge request agree.
        """
        return STATE.ci or {"enabled": False, "adopted": False}

    @server.feature("xbsl/docsAvailable")
    def _docs_available(params: object = None) -> dict:
        corpus = str(_param(params, "corpus", docs.CORPUS_ELEMENT) or docs.CORPUS_ELEMENT)
        return {"available": docs.available(corpus=corpus), "corpora": docs.corpora()}

    @server.feature("xbsl/docsSearch")
    def _docs_search(params: object) -> dict:
        query = str(_param(params, "query", "") or "")
        limit = int(_param(params, "limit", 20) or 20)
        corpus = str(_param(params, "corpus", docs.CORPUS_ELEMENT) or docs.CORPUS_ELEMENT)
        return {"hits": docs.search(query, limit=limit, corpus=corpus)}

    @server.feature("xbsl/docsPage")
    def _docs_page(params: object) -> dict:
        corpus = _param(params, "corpus", None)
        return docs.page(str(_param(params, "id", "") or ""), corpus=str(corpus) if corpus else None) or {}

    @server.feature("xbsl/docsTree")
    def _docs_tree(params: object = None) -> dict:
        corpus = str(_param(params, "corpus", docs.CORPUS_ELEMENT) or docs.CORPUS_ELEMENT)
        return {"nodes": docs.tree(corpus=corpus)}

    @server.feature("xbsl/docsAsset")
    def _docs_asset(params: object) -> dict:
        corpus = str(_param(params, "corpus", docs.CORPUS_ELEMENT) or docs.CORPUS_ELEMENT)
        a = docs.asset(str(_param(params, "id", "") or ""), corpus=corpus)
        if not a:
            return {}
        return {"id": a["id"], "mime": a["mime"], "base64": base64.b64encode(a["bytes"]).decode("ascii")}

    def _owner_hits(member: str) -> list[dict]:
        """The types that declare the member, as docs hits - what the panel offers to choose between.

        The snippet is the member's own block on that page, so the choice is made by what the
        member DOES there rather than by what the type's opening sentence says.
        """
        hits = []
        for _title, pid in docs.member_places(member)[1]:
            rec = docs.page(pid)
            if not rec:  # pragma: no cover - the place came from a page of its own
                continue
            block = docs.member_block(rec.get("html") or "", member)
            hits.append({
                "id": rec["id"], "title": rec["title"], "qualified": rec["qualified"],
                "kind": rec["kind"], "availability": rec["availability"], "url": rec["url"],
                "snippet": docs.plain_text(block[1])[:200] if block else "",
            })
        return hits

    @server.feature("xbsl/docsForSymbol")
    def _docs_for_symbol(params: object) -> dict:
        uri = _param(params, "uri")
        pos = _param(params, "position")
        if not uri or pos is None:
            return {}
        name, member, query = docs_symbol_at(
            uri, int(_param(pos, "line", 0) or 0), int(_param(pos, "character", 0) or 0)
        )
        if not name and not member:
            # A name of the project's own, or a local variable: no page documents IT, but the
            # word may still have one, and answering with nothing made the panel say "no
            # symbol under the cursor" over a method the reader is looking straight at.
            if not query:
                return {}
            return {"name": query, "page": None, "member": "", "anchor": "",
                    "candidates": docs.search(query, limit=8)}
        # A MEMBER first: it is documented inside the page of the type that declares it, and
        # that block is the answer to the question asked - the type's page alone was the
        # nearest thing the panel could show, and a bare member fell through to full-text
        # candidates, where the word ranks by accident.
        found = docs.member_doc(member) if member else {}
        if found and not found.get("owners"):
            return {"name": found["member"], "page": found["page"], "candidates": [],
                    "member": found["member"], "anchor": found["anchor"]}
        if name:
            pid = docs.for_symbol(name)
            if pid:
                return {"name": name, "page": docs.page(pid), "candidates": [],
                        "member": "", "anchor": ""}
        if found:
            # Several types declare it: the pages of those types are the candidates, and a
            # full-text search over the same word would have buried them among mentions.
            return {"name": found["member"], "page": None, "member": found["member"],
                    "anchor": "", "candidates": _owner_hits(found["member"])}
        # No confident page (an unknown type, a project name) - candidates to choose from.
        return {"name": name or member, "page": None, "member": "", "anchor": "",
                "candidates": docs.search(query, limit=8)}

    @server.feature("xbsl/docsByName")
    def _docs_by_name(params: object) -> dict:
        # A type/symbol name -> its documentation page id, title and a one-line summary. Feeds the
        # metadata-tree category tooltip (a brief description plus a link into the docs panel).
        name = str(_param(params, "name", "") or "")
        pid = docs.for_symbol(name) if name else None
        if not pid:
            return {}
        rec = docs.page(pid) or {}
        return {"id": pid, "title": rec.get("title") or name, "summary": docs.summary(pid)}

    # --- ui schema (the designer's palette and properties panel are thin clients) --------

    @server.feature("xbsl/uiSchema")
    def _ui_schema(params: object = None) -> dict:
        # Without parameters - the palette catalog (components, no property lists);
        # with {"component": name} - the full schema of one component. Both degrade to
        # {"available": False} when the dataset has no ui schema (the docsAvailable pattern).
        name = _opt_str(params, "component")
        if name:
            return uischema.component(name)
        return uischema.catalog()

    @server.feature("xbsl/formKeys")
    def _form_keys(params: object = None) -> dict:
        # The pairs of the form structure keys (`Content` -> `Содержимое`): the designer of the
        # editor parses the yaml on its own and would otherwise render an English form as an
        # empty frame. The pairs come from the platform dictionary, never from a guess.
        from xbsl import formmodel, uischema

        # The keys: the members of an inline value object (`Size` of a font), the component
        # PROPERTIES - a frame reads `Value`, `Title`, `Layout` as much as `Content` - and the
        # structure keys, each later table winning over the one before.
        aliases = dict(uischema.literal_member_aliases())
        aliases.update(uischema.property_aliases())
        aliases.update(formmodel.key_aliases())  # the structure keys win: they are exact
        # The types go beyond the palette (a button's `UsualCommand`), and the values of the
        # enumerated properties travel in a field of their own, keyed by the property: the same
        # English word is a different value in different enumerations.
        return {
            "aliases": aliases,
            "types": uischema.type_aliases(),
            "values": uischema.value_aliases(),
        }

    @server.feature("xbsl/metaKeys")
    def _meta_keys(params: object = None) -> dict:
        # The formKeys counterpart for configuration elements: pairs of the ELEMENT keys
        # (`Attributes` -> `Реквизиты`). The metadata tree of the editor parses the yaml itself,
        # so without them an English object shows empty branches - the sections are looked up by
        # their Russian names while the file spells English ones. Pairs come from the `en` of the
        # metamodel classes, never from a guess; no data - an empty map, and the tree behaves as
        # before (Russian keys only).
        if not metamodel.available():
            return {"available": False, "aliases": {}}
        return {"available": True, "aliases": metamodel.key_aliases()}

    @server.feature("xbsl/metadataSchema")
    def _metadata_schema(params: object = None) -> dict:
        # The uiSchema counterpart for configuration elements: without parameters - the kinds
        # covered; with {"kind": "Справочник"} - the properties applicable to that kind, so the
        # panel can offer the ones a file does not set yet. Degrades to {"available": False}
        # without generated data. Names follow the project's development language, the way
        # completion does - the panel matches them against the keys written in the yaml.
        if not metamodel.available():
            return {"available": False}
        lang = _project_language(str(STATE.root) if STATE.root else None)
        kind = _opt_str(params, "kind")
        if not kind:
            return {"available": True, "kinds": list(metamodel.kinds())}
        # A nested node asks with its path: `sections` are the collection keys from the root down
        # (Реквизиты, ТабличныеЧасти/Реквизиты), `names` are the `Имя` of the item on each level -
        # the metamodel dispatches by it, so `Код` gets its own class, not the ordinary attribute
        # one. Flat arrays on purpose: nested objects do not survive the pygls deserialization.
        sections = _opt_str_list(params, "sections")
        names = _opt_str_list(params, "names")
        cls = metamodel.class_for_kind(kind)
        if sections:
            path = tuple(zip(sections, list(names) + [None] * (len(sections) - len(names))))
            cls = metamodel.item_class(kind, path)
            if not cls:
                return {"available": True, "kind": kind, "props": {}}
            props = metamodel.localized(metamodel.properties_of_class(cls), lang)
        elif cls is None and metamodel.has_class(kind):
            # A descriptor CLASS name in place of an element kind - see the MCP twin.
            cls = kind
            props = metamodel.localized(metamodel.properties_of_class(cls), lang)
        else:
            props = metamodel.localized(metamodel.properties(kind), lang)
        if not props:
            return {"available": True, "kind": kind, "class": cls, "props": {}}
        # The values a project of its compatibility mode may write: the panel offers only them,
        # while a value the file already holds stays shown whatever its mode.
        mode = _project_mode(str(STATE.root) if STATE.root else None)
        enums = {}
        for record in props.values():
            name = record.get("enum")
            if name and name not in enums:
                enums[name] = enum_values_in(name, lang, mode)
        return {
            "available": True,
            "kind": kind,
            "class": cls,
            "props": props,
            "enums": enums,
        }

    # --- metadata scaffolding (the extension's tree is a thin client of these methods) ----
    #
    # The server only computes the changes (xbsl.scaffold) and returns the complete new
    # file texts; the client applies them via WorkspaceEdit - this preserves undo and
    # dirty buffers. Files being edited are read from open editor buffers, not from disk.

    def _buffer_reader(path: Path) -> str:
        # Return the LIVE editor buffer (with unsaved edits), NOT the file on disk: form
        # operations compute text offsets against this text and the client applies the resulting
        # edits to the same live document, so a stale disk copy here corrupts the yaml. Matched
        # by filesystem path (see open_doc_source - the uri string spellings differ).
        open_docs = getattr(server.workspace, "text_documents", None) or {}
        src = open_doc_source(open_docs, path)
        return src if src is not None else engine.load(path).text

    def _meta_op(op, *args, **kwargs) -> dict:
        try:
            return op(*args, **kwargs).as_dict()
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": str(exc)}

    def _meta_root(params: object) -> Path:
        raw = _param(params, "root")
        if raw:
            return Path(str(raw))
        if STATE.root is not None:
            return STATE.root
        return Path.cwd()

    @server.feature("xbsl/metaCapabilities")
    def _meta_capabilities(_params: object = None) -> dict:
        # kinds - kinds creatable from a name alone (the tree menu); kinds that need data
        # from the caller (e.g. Отчет - a source and a layout) are not included here but
        # are present in allKinds.
        return {
            "version": __version__,
            "kinds": scaffold.bare_kinds(),
            "allKinds": sorted(scaffold.KIND_SPECS),
            "fieldKinds": {k: list(v) for k, v in scaffold.KIND_SECTIONS.items()},
            "formKinds": list(scaffold.FORM_KINDS),
        }

    @server.feature("xbsl/metaNewObject")
    def _meta_new_object(params: object) -> dict:
        return _meta_op(
            scaffold.op_new_object,
            Path(str(_param(params, "directory"))),
            str(_param(params, "kind")),
            str(_param(params, "name")),
            scope=_opt_str(params, "scope"),
            environment=_opt_str(params, "environment"),
            access=_opt_str(params, "access"),
            routes=_opt_str(params, "routes"),
            presentation=_opt_str(params, "presentation"),
            object_presentation=_opt_str(params, "objectPresentation"),
            record_presentation=_opt_str(params, "recordPresentation"),
            periodicity=_opt_str(params, "periodicity"),
        )

    def _props_param(params: object) -> dict[str, str]:
        """{property: value} passed as two parallel arrays (nested objects do not survive
        the pygls deserialization - the same reason metadataSchema takes flat arrays)."""
        keys = _opt_str_list(params, "propKeys")
        values = _opt_str_list(params, "propValues")
        return {k: (values[i] if i < len(values) else "") for i, k in enumerate(keys)}

    @server.feature("xbsl/metaAddField")
    def _meta_add_field(params: object) -> dict:
        return _meta_op(
            scaffold.op_add_field,
            Path(str(_param(params, "path"))),
            str(_param(params, "fieldKind")),
            str(_param(params, "name")),
            type_=_opt_str(params, "type"),
            tabular=_opt_str(params, "tabular"),
            props=_props_param(params) or None,
            doc=_opt_str(params, "doc"),
            reader=_buffer_reader,
        )

    @server.feature("xbsl/metaSetFieldProperty")
    def _meta_set_field_property(params: object) -> dict:
        return _meta_op(
            scaffold.op_set_field_property,
            Path(str(_param(params, "path"))),
            str(_param(params, "fieldKind")),
            str(_param(params, "name")),
            _props_param(params),
            tabular=_opt_str(params, "tabular"),
            reader=_buffer_reader,
        )

    @server.feature("xbsl/metaAddForm")
    def _meta_add_form(params: object) -> dict:
        raw_forms = _param(params, "forms")
        forms = [str(f) for f in raw_forms] if raw_forms else None
        path = _opt_str(params, "path")
        min_width = _param(params, "cardMinWidth")
        return _meta_op(
            scaffold.op_add_form,
            _meta_root(params),
            name=_opt_str(params, "name"),
            yaml_path=Path(path) if path else None,
            forms=forms,
            overwrite=bool(_param(params, "overwrite", False)),
            card_min_width=int(min_width) if min_width else None,
            card_placeholder=_opt_str(params, "cardPlaceholder"),
            reader=_buffer_reader,
        )

    @server.feature("xbsl/httpMethods")
    def _http_methods(_params: object) -> dict:
        """The HTTP verbs a route may declare, in the platform's order.

        The editor offers them in its pick list; keeping the list here means there is one
        copy of it, and a client that cannot ask (an older engine) falls back to free text
        rather than to a stale copy of its own.
        """
        return {"methods": list(scaffold.HTTP_METHODS)}

    @server.feature("xbsl/metaAddRoute")
    def _meta_add_route(params: object) -> dict:
        """Flat params {path, routes} or {path, template, methods} - the same operation.

        The second form is for a caller that has the template and the verbs apart (the tree
        of the editor, where one is the node and the others come from a pick): composing the
        routes string is the engine's business, not the client's.
        """
        routes = str(_param(params, "routes", "") or "")
        if not routes:
            methods = _param(params, "methods") or []
            try:
                routes = scaffold.routes_for(
                    str(_param(params, "template", "") or ""), [str(m) for m in methods]
                )
            except scaffold.ScaffoldError as exc:
                return {"error": str(exc)}
        return _meta_op(
            scaffold.op_add_route,
            Path(str(_param(params, "path"))),
            routes,
            reader=_buffer_reader,
        )

    @server.feature("xbsl/localizationInfo")
    def _localization_info(params: object) -> dict:
        """The languages a LocalizedStrings element may be translated into.

        The editor asks before offering the pick: the candidates are the declared
        localization languages minus the default one and the translations already present -
        that knowledge is the engine's, a client copy of it would drift.
        """
        try:
            return scaffold.localization_info(
                Path(str(_param(params, "path"))), reader=_buffer_reader
            )
        except (scaffold.ScaffoldError, OSError) as exc:
            return {"error": str(exc)}

    @server.feature("xbsl/localizationStrings")
    def _localization_strings(params: object) -> dict:
        """Every localized string of the project in one language, for the form wireframe.

        A `$Dictionary.Key` value used to be drawn as the key's last segment - the page read as
        a row of identifiers. The texts live in the localization elements, and finding them is
        the engine's business: the client would have to learn the fallback to the default
        language and both spellings of the sections.
        """
        root = _param(params, "root")
        base = Path(str(root)) if root else STATE.root
        if base is None:
            return {"strings": {}, "language": None, "default": None}
        try:
            return scaffold.localization_strings(base, str(_param(params, "language") or "") or None)
        except (scaffold.ScaffoldError, OSError) as exc:
            return {"error": str(exc)}

    @server.feature("xbsl/metaAddLocalization")
    def _meta_add_localization(params: object) -> dict:
        return _meta_op(
            scaffold.op_add_localization,
            Path(str(_param(params, "path"))),
            str(_param(params, "language")),
            reader=_buffer_reader,
        )

    @server.feature("xbsl/metaAddSubsystem")
    def _meta_add_subsystem(params: object) -> dict:
        uses = _param(params, "uses")
        return _meta_op(
            scaffold.op_add_subsystem,
            Path(str(_param(params, "parentDir"))),
            str(_param(params, "name")),
            representation=_opt_str(params, "representation"),
            auto_interface=bool(_param(params, "autoInterface", True)),
            uses=[str(u) for u in uses] if uses else None,
        )

    # The operations below walk every source under the root - the placement of every object,
    # the references across the project - so they run on a worker thread: a move judged over a
    # large project must not hold the diagnostics of an open buffer back.

    def _sources_reader(path: Path) -> str:
        try:
            return _buffer_reader(path)
        except RuntimeError:
            # No workspace yet (a request racing the handshake, a handler driven in tests).
            return engine.load(path).text

    @server.feature("xbsl/metaProjectInfo")
    @server.thread()
    def _meta_project_info(params: object) -> dict:
        """The scaffold.project_info answer - the placement of every object (subsystem, package,
        namespace) and the list of packages. Read only: the metadata tree of the editor draws
        its package nodes from it instead of guessing the placement from the folders."""
        try:
            return scaffold.project_info(
                _meta_root(params),
                kind=_opt_str(params, "kind"),
                subsystem=_opt_str(params, "subsystem"),
                brief=bool(_param(params, "brief", False)),
                package=_opt_str(params, "package"),
                project=_opt_str(params, "project"),
                reference=bool(_param(params, "reference", False)),
            )
        except (scaffold.ScaffoldError, OSError) as exc:
            return {"error": str(exc)}

    @server.feature("xbsl/metaMoveObject")
    @server.thread()
    def _meta_move_object(params: object) -> dict:
        return _meta_op(
            scaffold.op_move_object,
            _meta_root(params),
            Path(str(_param(params, "path"))),
            Path(str(_param(params, "targetDir"))),
            reader=_sources_reader,
        )

    @server.feature("xbsl/metaDeleteObject")
    @server.thread()
    def _meta_delete_object(params: object) -> dict:
        """The plan of deleting an object whole: `deletes`, and the mentions left in `notes`.

        Flat params {path} - the object's yaml - or {name}. The files are the ones delete-object
        removes (scaffold.object_family): the forms, the query of a virtual table and the WSDL
        descriptions of a SOAP service client go with the yaml and the modules. The editor
        deletes the planned files itself, in one WorkspaceEdit that an undo brings back.
        """
        path = _opt_str(params, "path")
        return _meta_op(
            scaffold.op_delete_object,
            _meta_root(params),
            _opt_str(params, "name"),
            yaml_path=Path(path) if path else None,
            reader=_sources_reader,
        )

    @server.feature("xbsl/metaRenamePackage")
    @server.thread()
    def _meta_rename_package(params: object) -> dict:
        return _meta_op(
            scaffold.op_rename_package,
            _meta_root(params),
            Path(str(_param(params, "packageDir"))),
            str(_param(params, "newName")),
            reader=_sources_reader,
        )

    # The folders of resources: the metadata tree moves a file between them, renames and deletes
    # one. Compute only, like the rest of the family - a deletion comes back as a plan the editor
    # shows before applying it.
    @server.feature("xbsl/metaMoveResource")
    @server.thread()
    def _meta_move_resource(params: object) -> dict:
        return _meta_op(
            scaffold.op_move_resource,
            _meta_root(params),
            Path(str(_param(params, "path"))),
            Path(str(_param(params, "targetDir"))),
            reader=_sources_reader,
        )

    @server.feature("xbsl/metaRenameResourceFolder")
    @server.thread()
    def _meta_rename_resource_folder(params: object) -> dict:
        return _meta_op(
            scaffold.op_rename_resource_folder,
            _meta_root(params),
            Path(str(_param(params, "folderDir"))),
            str(_param(params, "newName")),
            reader=_sources_reader,
        )

    @server.feature("xbsl/metaDeleteResourceFolder")
    @server.thread()
    def _meta_delete_resource_folder(params: object) -> dict:
        return _meta_op(
            scaffold.op_delete_resource_folder,
            _meta_root(params),
            Path(str(_param(params, "folderDir"))),
            reader=_sources_reader,
        )

    @server.feature("xbsl/metaResourceReferences")
    @server.thread()
    def _meta_resource_references(params: object) -> dict:
        """Every place that names a resource file or a folder (scaffold.resource_references).
        Read only: the metadata tree shows the answer in the references view."""
        try:
            return scaffold.resource_references(
                _meta_root(params), Path(str(_param(params, "path"))), reader=_sources_reader,
            )
        except (scaffold.ScaffoldError, OSError) as exc:
            return {"error": str(exc)}

    @server.feature("xbsl/docComment")
    def _doc_comment(params: object) -> dict:
        """Read or plan a documentation comment edit against the current editor buffer."""
        try:
            if _param(params, "offsetEncoding") != "unicode-codepoint":
                return {"error": "documentation comment offsets must be Unicode code points"}
            path = _form_path(params)
            text = _form_reader(path)
            offset = int(_param(params, "offset", 0) or 0)
            if str(_param(params, "op", "get") or "get") == "get":
                return doccomments.inspect(text, offset).as_dict()
            if str(_param(params, "op", "")) == "set":
                return doccomments.plan(
                    text, offset, str(_param(params, "text", "") or ""),
                    str(_param(params, "expected")) if _param(params, "expected") is not None else None,
                )
            return {"error": "unknown documentation comment operation"}
        except (OSError, ValueError, scaffold.ScaffoldError) as exc:
            return {"error": str(exc)}

    # --- form designer (the structure view is a thin client of these methods) ------------
    #
    # Like the meta* family, the server only computes; the editor applies the edits via
    # WorkspaceEdit (native undo/redo) and re-reads the tree afterwards - node ids are
    # positional and valid only until the next change. Dirty buffers come through
    # _buffer_reader. xbsl/formTree carries the tree with COMPACT properties (key, kind,
    # valuePreview - no spans): enough for the tree view; the full per-property spans
    # come from xbsl/formNodeAt for one node at a time, together with the nearest parent
    # COMPONENT (slots skipped) so the properties panel can serve a slot hit.

    def _form_path(params: object) -> Path:
        uri = _param(params, "uri")
        path = uri_to_path(str(uri)) if uri else None
        if path is None:
            raise scaffold.ScaffoldError(f"Некорректный uri: {uri}")
        return path

    def _form_reader(path: Path) -> str:
        try:
            return _buffer_reader(path)
        except RuntimeError:
            # pygls raises until the workspace exists (a request racing the handshake,
            # or a handler driven directly in tests) - fall back to the file on disk.
            return engine.load(path).text

    @server.feature("xbsl/formTree")
    def _form_tree(params: object) -> dict:
        try:
            form = formedits.load_form(_form_path(params), reader=_form_reader)
        except scaffold.ScaffoldError as exc:
            return {"available": False, "reason": str(exc), "root": None}
        return {
            "available": True,
            "root": formmodel.node_dict(form.root, property_spans=False),
            # The component's own Свойства records (the "Data" panel), NOT tree nodes.
            "componentProperties": formmodel.component_properties_dicts(form),
        }

    @server.feature("xbsl/formNodeAt")
    def _form_node_at(params: object) -> dict:
        try:
            form = formedits.load_form(_form_path(params), reader=_form_reader)
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        node = formmodel.node_at(form, int(_param(params, "offset", 0) or 0))
        if node is None:
            return {"node": None}
        parent = formmodel.parent_component(form, node)
        return {
            "node": formmodel.node_dict(node, property_spans=True, deep=False),
            # The nearest parent COMPONENT without children (null for the root): a slot
            # hit resolves to its owner, a component hit skips its slot.
            "parent": (
                formmodel.node_dict(parent, property_spans=True, deep=False)
                if parent is not None else None
            ),
        }

    @server.feature("xbsl/formEdit")
    def _form_edit(params: object) -> dict:
        # {uri, op, args} or {uri, op, <arguments flat in params>} ->
        # {edits: [{start, end, newText}], node: {id, span} | null, notes?: [str]};
        # offsets are relative to the CURRENT buffer text the edits were computed from.
        # Over the real pygls channel a nested args object arrives as a namedtuple,
        # not a dict (see _plain_params) - both shapes and both spellings are accepted.
        # The property_* operations return a pseudo node id "Свойства/<Имя>" that only
        # carries the record span for the cursor jump.
        raw_args = _plain_params(_param(params, "args"))
        args: dict = raw_args if isinstance(raw_args, dict) else {}
        for key in _FORM_EDIT_ARG_KEYS:
            if key not in args:
                value = _plain_params(_param(params, key))
                if value is not None:
                    args[key] = value
        try:
            text = _form_reader(_form_path(params))
            result = formedits.apply_operation(
                text, str(_param(params, "op", "") or ""), args,
            )
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": str(exc)}
        out = {"edits": result.edits_dicts(), "node": result.node_dict()}
        if result.notes:
            out["notes"] = list(result.notes)
        return out

    @server.feature("xbsl/searchForms")
    def _search_forms(params: object) -> dict:
        # Structural search across forms (hook 10). The extension gathers the form texts (live
        # buffers) and sends two parallel arrays plus the query; the engine zips and matches them.
        # {paths: [str], texts: [str], query: str} -> {matches: [{path, nodeId, name, type, line}]}.
        paths = _param(params, "paths", []) or []
        texts = _param(params, "texts", []) or []
        query = str(_param(params, "query", "") or "")
        forms = [{"path": str(p), "text": str(t)} for p, t in zip(paths, texts)]
        return {"matches": formsearch.search_forms(forms, query)}

    @server.feature("xbsl/bindingComplete")
    def _binding_complete(params: object) -> dict:
        # Component-reference completions for the form binding editor (flat params
        # {uri, prefix}): =Components.<part> -> the form's components, =Components.<comp>.<part>
        # -> members of that component's TYPE. The other binding contexts (=Object.<attr>,
        # enum values, bindings already used in the form) are the editor's own. The form is
        # taken from the uri stem, the components from the project index and the members from
        # the stdlib dataset. Never raises: any failure degrades to an empty list, like the
        # neighboring defensive endpoints.
        try:
            uri = _param(params, "uri")
            prefix = str(_param(params, "prefix", "") or "")
            path = uri_to_path(str(uri)) if uri else None
            if path is None or STATE.lookup is None:
                return {"completions": []}
            try:
                catalog = dataset.load_json("stdlib.json")
            except Exception:  # noqa: BLE001 - the dataset may be missing, do not break completion
                catalog = {}
            members = {
                **(catalog.get("type_members") or {}),
                **(catalog.get("facet_members") or {}),
            }
            completions = bindingcomplete.complete_binding(
                prefix, form_stem=path.stem, components=STATE.lookup, members=members,
            )
            return {"completions": completions}
        except Exception:  # noqa: BLE001 - a custom request must never crash the server
            return {"completions": []}

    # --- event handlers (hook 1: the properties panel's event rows) ----------------------
    #
    # Compute only, flat request params (top-level scalars - nested params break on the
    # pygls deserialization); the editor applies a multi-file WorkspaceEdit.

    @server.feature("xbsl/moduleHandlers")
    def _module_handlers(params: object) -> dict:
        # {uri} - the component yaml or the module itself. Returns {available, module:
        # uri|null, methods: [...], parseErrors}: available=False (module: null,
        # methods: []) when the paired .xbsl file does not exist.
        try:
            path = _form_path(params)
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        module_path = (
            path if path.suffix.lower() == ".xbsl" else formhandlers.module_path_for(path)
        )
        if not module_path.is_file():
            return {"available": False, "module": None, "methods": []}
        try:
            methods, errors = formhandlers.module_methods(_form_reader(module_path))
        except OSError as exc:
            return {"error": str(exc)}
        return {
            "available": True,
            "module": path_to_uri(module_path),
            "methods": methods,
            "parseErrors": errors,
        }

    @server.feature("xbsl/addHandler")
    def _add_handler(params: object) -> dict:
        """Flat params {uri, node, key, method?, signature?} -> the two-file plan.

        Response: method - the final handler name; created - the module FILE does not
        exist yet: moduleText carries its full content (the client creates the file)
        and moduleEdits is []; methodAdded - a stub was appended (False - bound to an
        existing method); yamlEdits - edits of the yaml buffer (empty when the key
        already binds the method); moduleEdits - edits of the existing module buffer;
        cursor - {uri, offset} of the handler method name (the jump target); notes -
        optional warnings. Offsets are relative to the buffers the plan was computed
        from; the client applies everything as one multi-file WorkspaceEdit.
        """
        try:
            yaml_path = _form_path(params)
            module_path = formhandlers.module_path_for(yaml_path)
            yaml_text = _form_reader(yaml_path)
            module_text = _form_reader(module_path) if module_path.is_file() else None
            plan = formhandlers.add_handler(
                yaml_text, module_text,
                str(_param(params, "node", "") or ""),
                str(_param(params, "key", "") or ""),
                method_name=_opt_str(params, "method"),
                event_signature=_opt_str(params, "signature"),
            )
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": str(exc)}
        module_uri = path_to_uri(module_path)
        edits = lambda items: [
            {"start": e.start, "end": e.end, "newText": e.new_text} for e in items
        ]
        out = {
            "method": plan.method,
            "created": plan.created,
            "methodAdded": plan.method_added,
            "yamlEdits": edits(plan.yaml_edits),
            "moduleUri": module_uri,
            "moduleEdits": edits(plan.module_edits),
            "cursor": {"uri": module_uri, "offset": plan.cursor_offset},
        }
        if plan.created:
            out["moduleText"] = plan.new_module_text
        if plan.notes:
            out["notes"] = list(plan.notes)
        return out

    @server.feature("xbsl/addModuleMethod")
    def _add_module_method(params: object) -> dict:
        """Flat params {uri, method, key?} -> the module-only plan.

        The metadata counterpart of xbsl/addHandler. A metadata handler (the Handler of an
        HTTP method, of a job, of a log event) sits at a yaml OFFSET rather than at a
        component node, and the panel writes that property the way it writes any other one -
        so the engine is asked for the code alone. With `key` the stub is shaped after a
        handler already bound to the same key elsewhere in the yaml: nothing declares the
        signature of a metadata handler, but the neighbouring handlers of the same element
        are written against the same contract.

        Response: method, created (the module FILE is new - moduleText carries its content),
        methodAdded (False - the module already had the method, nothing was written),
        moduleUri, moduleEdits, cursor {uri, offset} of the method name, like - the
        neighbour the signature came from, notes.
        """
        try:
            yaml_path = _form_path(params)
            module_path = formhandlers.module_path_for(yaml_path)
            module_text = _form_reader(module_path) if module_path.is_file() else None
            method = str(_param(params, "method", "") or "")
            key = str(_param(params, "key", "") or "")
            like = ""
            shape: list[tuple[str, str | None]] = []
            returns: str | None = None
            if key and module_text is not None:
                methods, _errors = formhandlers.module_methods(module_text)
                shape, returns, like = formhandlers.signature_like(
                    _form_reader(yaml_path), key, methods, exclude=method
                )
            plan = formhandlers.add_module_method(module_text, method, shape, returns)
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": str(exc)}
        module_uri = path_to_uri(module_path)
        out = {
            "method": plan.method,
            "created": plan.created,
            "methodAdded": plan.method_added,
            "moduleUri": module_uri,
            "moduleEdits": [
                {"start": e.start, "end": e.end, "newText": e.new_text} for e in plan.module_edits
            ],
            "cursor": {"uri": module_uri, "offset": plan.cursor_offset},
        }
        if plan.created:
            out["moduleText"] = plan.new_module_text
        if like:
            out["like"] = like
        if plan.notes:
            out["notes"] = list(plan.notes)
        return out

    @server.feature("xbsl/removeHandler")
    def _remove_handler(params: object) -> dict:
        """Flat params {uri, node, key, dropMethod?} -> the two-file plan.

        The mirror of xbsl/addHandler: yamlEdits always unbind the event key, and with
        dropMethod the module loses the handler method itself (its annotations and the
        blank line that separated it). method - the name the key was bound to;
        methodRemoved - whether the module was touched; notes - why it was not (the key
        held an expression, the module has no such method). Offsets are relative to the
        buffers the plan was computed from; the client applies both as one WorkspaceEdit.
        """
        try:
            yaml_path = _form_path(params)
            module_path = formhandlers.module_path_for(yaml_path)
            yaml_text = _form_reader(yaml_path)
            module_text = _form_reader(module_path) if module_path.is_file() else None
            plan = formhandlers.remove_handler(
                yaml_text, module_text,
                str(_param(params, "node", "") or ""),
                str(_param(params, "key", "") or ""),
                drop_method=bool(_param(params, "dropMethod", False)),
            )
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": str(exc)}
        edits = lambda items: [
            {"start": e.start, "end": e.end, "newText": e.new_text} for e in items
        ]
        out = {
            "method": plan.method,
            "methodRemoved": plan.method_removed,
            "yamlEdits": edits(plan.yaml_edits),
            "moduleUri": path_to_uri(module_path),
            "moduleEdits": edits(plan.module_edits),
        }
        if plan.notes:
            out["notes"] = list(plan.notes)
        return out

    # --- object info (the "Data" panel: attributes of the form's object) -----------------

    @server.feature("xbsl/objectInfo")
    def _object_info(params: object) -> dict:
        # The mirror of MCP meta_object_info: flat {root?, name?, path?} -> the same
        # JSON (fields, tabulars, forms, access, register...). root defaults to the
        # server's source root; open module buffers are read through the buffer reader.
        raw_path = _opt_str(params, "path")
        try:
            return scaffold.object_info(
                _meta_root(params),
                name=_opt_str(params, "name"),
                yaml_path=Path(raw_path) if raw_path else None,
                reader=_buffer_reader,
            )
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc)}
        except OSError as exc:
            return {"error": str(exc)}

    return server


def _adopt_ci(args: argparse.Namespace) -> None:
    """Judge by the rule set of the project's CI job - the editor's half of `--as-ci`.

    The panel used to judge by the defaults while the CLI and the MCP server could already
    take the job's set, so the same tree got two verdicts and only one of them was the one
    that gates the merge. The set is read from the SAME place they read it - the `xbsl`
    command of the pipeline file - rather than from a copy of it in the settings: a copy is
    a second list to keep in step, which is the failure this whole feature exists to end.

    Unlike the CLI this does NOT refuse when there is no pipeline file. A refusal costs the
    CLI one run and the server the whole editing session, so the reason is written to stderr
    (the client shows the server's stderr in its output channel) and the settings' own rule
    set stands.

    That fallback is exactly why the outcome is also STORED: a line in the output channel is
    not something anyone reads while judging a finding, so the editor that asked for the
    job's set had no way of knowing it was judging by the settings instead. What is kept here
    is what `xbsl/ciStatus` answers - and the sentences are the engine's own, so the status
    bar says word for word what the channel does.
    """
    where = [args.project_root] if args.project_root else ["."]
    STATE.ci = {"enabled": True, "adopted": False}
    try:
        job = cijob.find(where, args.as_ci or None, args.as_ci_job)
    except cijob.CiLintError as exc:
        print(str(exc), file=sys.stderr)
        STATE.ci = cijob.refused(str(exc))
        return
    # Merged, not replaced, exactly as in the CLI: the settings' own rules stay on top of
    # the job's set, so a rule being tried out in the editor is not lost to the pipeline.
    STATE.select = (STATE.select or set()) | set(job.select) or None
    STATE.ignore = (STATE.ignore or set()) | set(job.ignore) or None
    STATE.enable = (STATE.enable or set()) | set(job.enable) or None
    STATE.other_systems = STATE.other_systems + list(job.other_systems)
    if not args.baseline:
        # `--no-baseline` in the job means the job trusts nothing frozen - the editor must
        # not mute findings the pipeline will report.
        STATE.baseline_arg = None if job.no_baseline else job.baseline_file()
    print(job.describe(), file=sys.stderr)
    if not args.as_ci_job and job.hint():
        print(job.hint(), file=sys.stderr)
    if job.note():
        print(job.note(), file=sys.stderr)
    # The same record the CLI report and the MCP answer carry, so one adoption is described
    # in one wording everywhere. The sentences come ready-made, in the language the server
    # was started with, and the client shows them instead of assembling its own.
    STATE.ci = job.as_dict(hint=not args.as_ci_job)
    # `line` is what `flags` is called here. An extension already published reads that name,
    # and losing the tooltip over a rename is a poor trade for one key.
    STATE.ci["line"] = STATE.ci["flags"]


def main() -> None:
    if LanguageServer is None:
        raise SystemExit(
            "xbsl-lsp: нужен extra [lsp] – установите пакет как `pip install \"xbsl[lsp]\"` (pygls)."
        )
    parser = i18n.ArgumentParser(prog="xbsl-lsp", description=i18n.t("cli.help.lsp.description"))
    parser.add_argument("--project-root", help=i18n.t("cli.help.lsp.project-root"))
    parser.add_argument("--select", help=i18n.t("cli.help.lsp.select"))
    parser.add_argument("--ignore", help=i18n.t("cli.help.lsp.ignore"))
    parser.add_argument("--enable", help=i18n.t("cli.help.lsp.enable"))
    parser.add_argument("--other-system", help=i18n.t("cli.help.lsp.other-system"))
    parser.add_argument("--as-ci", nargs="?", const="", help=i18n.t("cli.help.lsp.as-ci"))
    parser.add_argument("--as-ci-job", help=i18n.t("cli.help.lsp.as-ci-job"))
    parser.add_argument("--baseline", help=i18n.t("cli.help.lsp.baseline"))
    parser.add_argument("--templates", help=i18n.t("cli.help.lsp.templates"))
    parser.add_argument("--data-dir", help=i18n.t("cli.help.lsp.data-dir"))
    parser.add_argument("--lang", choices=i18n.LANGS, help=i18n.t("cli.help.lsp.lang"))
    args = parser.parse_args()
    if args.data_dir:
        dataset.set_data_root(args.data_dir)
    i18n.set_lang(args.lang)  # None keeps the env/locale precedence
    STATE.project_root_arg = args.project_root
    STATE.baseline_arg = args.baseline
    STATE.templates_arg = args.templates
    STATE.select = _rule_set(args.select)
    STATE.ignore = _rule_set(args.ignore)
    STATE.enable = _rule_set(args.enable)
    STATE.other_systems = [
        name.strip() for name in (args.other_system or "").split(",") if name.strip()
    ]
    if args.as_ci is not None or args.as_ci_job:
        _adopt_ci(args)
    comment_names.set_other_systems(STATE.other_systems)
    # The code and the plugins as they were loaded: every check later is judged against them
    # (see tell_if_stale).
    freshness.remember()
    _make_server().start_io()


if __name__ == "__main__":
    main()
