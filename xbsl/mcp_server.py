"""The toolkit's MCP adapter (a thin wrapper over xbsl.engine and xbsl.scaffold).

Run: xbsl-mcp  (or python -m xbsl.mcp_server). Transport - stdio.
The `mcp` dependency comes from an extra:  pip install "xbsl[mcp]".

Tools: linting (lint_paths/lint_source), the 1C:Element documentation (docs_*) and
metadata scaffolding (meta_*). Every meta_* tool that writes files also lints what it
wrote and returns the diagnostics - creation and validation in one round trip.

Diagnostic message language follows env XBSL_LANG (then the system locale, then ru), since
an MCP server takes no CLI flags.

Registration in Claude Code:
    claude mcp add xbsl -- xbsl-mcp
"""

from __future__ import annotations

# An `xbsl-mcp` stub made by an older release imports this module to start the bare server.
# The supervisor takes over its process here, before anything of the engine is imported
# (xbsl/mcp_supervisor.py); every other import of the module goes on as usual.
from xbsl import mcp_supervisor

mcp_supervisor.hand_over_from_old_stub()

import argparse
import asyncio
import difflib
import functools
import inspect
import os
import sys
import threading
from pathlib import Path
from typing import Any

try:
    import anyio
except ImportError:  # pragma: no cover - optional when the mcp extra is absent
    anyio = None  # type: ignore[assignment]

from xbsl import __version__
from xbsl import (
    baseline as baseline_data, dataset, docs, environment, formedits, formhandlers,
    cijob, formmodel, freshness, i18n, mcpcli, mcpjournal, metamodel, plugins, report,
    lint_scope, resource_usage, rundiff, scaffold, uischema,
)
from xbsl.cli import (
    CheckSettings, ProjectPart, _context_of, _filter_requested, baselines_of, discover,
    nested_roots, shared_reach, split_by_project, without_nested,
)
from xbsl.engine import (
    RULES, active_rules, is_source_file, load, load_text, matching_rules, near_rule_groups,
    run, run_sources, unknown_selectors,
)

# mcp 2.0 renamed the ergonomic server class and moved it: FastMCP from mcp.server.fastmcp
# became MCPServer in mcp.server.mcpserver, and the old module is gone rather than aliased -
# an untouched server meets the rename as a ModuleNotFoundError the moment the environment
# resolves mcp to 2.x. Nothing else the server uses changed: @tool() registration, the private
# _tool_manager that _forbid_unknown_arguments reaches into (checked on 2.0.0 - ToolManager,
# list_tools() and fn_metadata.arg_model are all still there) and run() over stdio.
try:
    from mcp.server.mcpserver import MCPServer as McpServer  # mcp 2.x
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP as McpServer  # mcp 1.x
    except ImportError as exc:  # pragma: no cover - hint when the dependency is absent
        raise SystemExit(
            "The 'mcp' package is missing. Install the MCP extra: pip install \"xbsl[mcp]\""
        ) from exc


def _new_server():
    """The server object, with the version passed wherever the class takes one.

    The version parameter is 2.x only, and without it serverInfo comes out empty there;
    1.x had no such parameter and stamped the version of the mcp package itself.
    """
    options = {}
    if "version" in inspect.signature(McpServer).parameters:
        options["version"] = __version__
    return McpServer("xbsl", **options)


mcp = _new_server()


# --- a stale engine ---------------------------------------------------------------------------
#
# The server imports its modules lazily. When the installation on disk is replaced under it
# (self-update, a pull in an editable checkout), the modules it loads later come from the new
# code while the ones in memory stay old, and a tool answers with crashes of rules that are
# nobody's bug (xbsl/freshness.py tells the story). So every tool but version_info first compares
# the version on disk with the one in memory - one small file per call - and then the engine's
# code files with the ones of the start, which a pull between two releases changes under the
# same number - a stat of their few folders per call, a walk over the files when a folder
# changed or every few seconds - and last the platform data files the server has read, a stat
# per file: a module takes constants from the term pairs at import, so a data file replaced
# under the server leaves it answering from the old one. On any change the tool refuses, naming
# the cure, instead of running on a mix. A tool that fails while the check still passed (a
# plugin's code changed, or an editor rewrote a file a moment ago) is checked against the
# fingerprint of all the sources taken at start. The server never exits over it: a client such
# as Codex does not start a failed server again. The first sighting of each state goes into the
# journal, where `xbsl mcp-log` shows it.
#
# Only the client can restart the server, and an agent calling the tools cannot. A new process
# can run the new code and read the new data, though, so the refusal of a tool the CLI can run
# carries `cli`: the command line of the same call (xbsl/mcpcli.py), started by this server's
# interpreter.
#
# Nor does the server restart itself: it speaks over the stdio of the process the client
# started, and exec does not keep that conversation. On Windows `os.execv` starts a NEW process
# and ends this one, so the client sees its server gone - and Codex does not start it again.
# Where exec keeps the process, the new image has lost the session: it waits for `initialize`
# and refuses every request before it ("Received request before initialization was
# complete"), while the client, initialized long ago, sends `tools/call`. Whatever the old image
# had read ahead from stdin is lost too, and the client waits for those answers forever. What
# does it safely is a different process, not a line in this one: `xbsl-mcp-supervisor`
# (xbsl/mcp_supervisor.py) owns stdio, runs this server as a worker behind it and replaces the
# worker, replaying the handshake. It reads `stale.ran` of a refusal: false means the tool did
# not run, and the same call goes to the new worker as it is.
#
# Plugins changed on disk are not a reason to refuse: the loaded plugin stays whole in memory and
# answers consistently - only not the way the CLI and CI answer now. So the tool runs, and a dict
# answer carries `stale` first, with the plugins loaded and installed and the advice to restart.

#: The tools that answer on a stale engine too: the one that names the environment.
_ANSWER_WHEN_STALE = frozenset({"version_info"})
#: The stale states already written into the journal: one record per state, not per call.
_journaled: set[tuple[str, str, str]] = set()
_JOURNAL_LOCK = threading.Lock()


def _journal_stale(found: dict, tool: str, error: str = "") -> None:
    # A change of the sources keeps the number: its fingerprint tells one change from the next.
    key = (found["reason"], found["on_disk"], found.get("fingerprint", ""))
    with _JOURNAL_LOCK:
        if key in _journaled:
            return
        _journaled.add(key)
    mcpjournal.record("stale", tool=tool, **found, **({"error": error[:500]} if error else {}))


def _stale_answer(found: dict, message: str, same: dict | None = None, *, ran: bool) -> dict:
    """The refusal: the message, the CLI command of the same call when there is one, the state.

    `stale.ran` says whether the tool ran before this answer. False: it was refused on sight of
    the replaced engine, nothing was done, and the same call can be sent again as it is to a new
    process - the supervisor (xbsl/mcp_supervisor.py) does exactly that. True: it failed on the
    way and may have written something before it did.
    """
    stale = {**found, "location": environment.location(), "ran": ran}
    if not same:
        return {"error": message, "stale": stale}
    return {"error": f"{message}. {i18n.t('mcpcli.same-call')}", **same, "stale": stale}


def _warned(answer, found: dict, same: dict | None = None):
    """The answer of a tool that ran with the plugins loaded at start, the plugins on disk
    being others: `stale` goes first in a dict answer. Another answer (a list) is left as it
    is - the journal still hears it, and version_info names the state.

    `same` is the CLI command of the call (see mcpcli.same_call): the record carries it, so
    the answer by the plugins on disk is one command away, as it is on a refusal.
    """
    if not isinstance(answer, dict) or "stale" in answer:
        return answer
    message = i18n.t("freshness.plugins-warning", state=freshness.describe(found))
    if same:
        message = f"{message}. {i18n.t('mcpcli.same-call-plugins')}"
    stale = {**found, "location": environment.location(), "message": message, **(same or {})}
    return {"stale": stale, **answer}


def _stale_guard(fn):
    """The tool behind the check: refused on a stale engine, its failure explained on one,
    its answer marked when the plugins on disk are not the loaded ones."""
    signature = inspect.signature(fn)

    def same_call(args: tuple, kwargs: dict) -> dict | None:
        """The CLI command of this call (xbsl/mcpcli.py): its arguments, defaults included."""
        try:
            bound = signature.bind(*args, **kwargs)
        except TypeError:
            return None
        bound.apply_defaults()
        return mcpcli.same_call(fn.__name__, dict(bound.arguments))

    @functools.wraps(fn)
    def call(*args, **kwargs):
        found = freshness.call_state()
        if found is not None:
            _journal_stale(found, fn.__name__)
            return _stale_answer(found, freshness.refusal(found), same_call(args, kwargs),
                                 ran=False)
        freshness.take_noted()  # a crash an earlier call noted is not this call's
        try:
            answer = fn(*args, **kwargs)
        except Exception as exc:
            found = freshness.state(sources=True)
            if found is None:
                raise
            error = f"{type(exc).__name__}: {exc}"
            _journal_stale(found, fn.__name__, error)
            return _stale_answer(found, freshness.failure(found, error),
                                 same_call(args, kwargs), ran=True)
        noted = freshness.take_noted()
        if noted is not None:
            _journal_stale(noted, fn.__name__)
        found = freshness.plugins_state()
        if found is not None:
            _journal_stale(found, fn.__name__)
            answer = _warned(answer, found, same_call(args, kwargs))
        return answer

    return call


def _offload_to_thread(fn, target):
    """Wrap a sync tool so the MCP event loop runs it in a worker thread.

    FastMCP/MCPServer executes plain `def` tools synchronously on the asyncio event loop, so
    a slow call like `lint_paths` blocks every concurrent request until it finishes. Offloading
    to a worker thread keeps the event loop responsive while preserving `fn`'s signature,
    annotations, docstring and `__wrapped__` pointer for Pydantic schema generation.
    """

    @functools.wraps(fn)
    async def async_tool(*args, **kwargs):
        if anyio is not None:
            return await anyio.to_thread.run_sync(functools.partial(target, *args, **kwargs))
        return await asyncio.to_thread(target, *args, **kwargs)

    return async_tool


def _guarded_registration(register):
    """`mcp.tool` that puts the stale-engine check and thread offload in front of every tool.

    The module keeps the plain function under its name - the tests and the tools that call one
    another reach the code itself; the server holds the async guarded wrapper.
    """

    def tool(*args, **kwargs):
        decorate = register(*args, **kwargs)

        def apply(fn):
            target = fn if fn.__name__ in _ANSWER_WHEN_STALE else _stale_guard(fn)
            decorate(_offload_to_thread(fn, target))
            return fn

        return apply

    return tool


mcp.tool = _guarded_registration(mcp.tool)


def _as_set(value: list[str] | None) -> set[str] | None:
    return set(value) if value else None


def _resolve_param(
    canonical: str,
    value: str | None,
    **aliases: str | None,
) -> tuple[str | None, str | None]:
    """Resolve a canonical parameter and its accepted aliases.

    Returns `(resolved, None)` on success or `(None, error)` when neither the canonical
    parameter nor any alias carries a non-blank value, or when two supplied parameters
    disagree. Passing the same value under both names is accepted.
    """
    provided: list[tuple[str, str]] = []
    for param_name, raw in ((canonical, value), *aliases.items()):
        if raw is not None and raw.strip():
            provided.append((param_name, raw))
    if not provided:
        return None, i18n.t("mcp.param-required", param=canonical, aliases=", ".join(aliases))
    first_name, first_value = provided[0]
    for other_name, other_value in provided[1:]:
        if other_value != first_value:
            return None, i18n.t("mcp.param-conflict", first=first_name, second=other_name)
    return first_value, None


def _forbid_unknown_arguments() -> None:
    """Make a misspelled argument an ERROR instead of a silent no-op.

    FastMCP builds a pydantic model per tool, and pydantic IGNORES unknown keys by default:
    a caller who guesses a name (`rules` for `select`, `doc_id` for `id`) gets the tool's
    DEFAULT behaviour and reads it as "the parameter does not work" - the filter looked
    broken while it was simply never passed. With extra="forbid" the offending name is
    reported back. Called once, after every tool is registered; the private manager is
    reached defensively, since a silent ignore is the status quo, not a regression.
    """
    manager = getattr(mcp, "_tool_manager", None)
    lister = getattr(manager, "list_tools", None)
    if lister is None:
        return
    for tool in lister():
        model = getattr(getattr(tool, "fn_metadata", None), "arg_model", None)
        config = getattr(model, "model_config", None)
        if config is None:
            continue
        config["extra"] = "forbid"
        model.model_rebuild(force=True)


@mcp.tool()
def list_rules(
    select: list[str] | None = None,
    ignore: list[str] | None = None,
    filter: str = "",
) -> list[dict] | dict:
    """List the available linter rules (id, title, tier, scope, severity).

    select - answer about these rules alone (a rule id, a group, or a tier letter A/B/C/D);
    ignore - leave these out. Without either one the whole registry is listed.
    filter - narrow by a word, case-insensitive. A word that IS a group (the part of an id
             before '/') asks for that group and answers with it alone: "code" gives the
             rules of `code/` and nothing else. Any other word is looked for as a rule id
             substring or as a word of the title or of the rule's own description - every
             i18n text registered under the rule's id (the title and the message templates
             its diagnostics are built from), in either language, plus its English
             docstring. docs/RULES.md is not read - it ships with neither the sdist nor the
             wheel. Combines with select/ignore (narrows further, not instead of them).
             Blank (the default) lists everything select/ignore leave. A filter that
             matches nothing answers {"error", "near_groups"} instead of an empty list - the
             groups closest to it by spelling, e.g. a typo of "style".

    A rule that judges by a NUMBER also carries `params`: for each one the `name`, the
    `value` in force here, the `default` it ships with, the `env` variable that overrides it
    and a one-line `doc`. Ask for the rule by id when that is what you need - the threshold
    used to be found by rewriting the code around a guess and re-running the linter.
    """
    chosen, excluded = _as_set(select), _as_set(ignore)
    listed = active_rules(chosen, excluded) if chosen or excluded else list(RULES)
    narrowed = matching_rules(listed, filter)
    if filter.strip() and not narrowed:
        # The same refusal the CLI prints, from the same catalog: an English-speaking
        # client used to get this one line in Russian while every other answer honoured
        # the language it had chosen.
        groups = near_rule_groups(listed, filter)
        key = "cli.no-rules-filter" if groups else "cli.no-rules-filter-none"
        return {
            "error": i18n.t(key, filter=filter, groups=", ".join(groups)),
            "near_groups": groups,
        }
    return [r.as_dict() for r in sorted(narrowed, key=lambda x: (x.tier, x.id))]


@mcp.tool()
def version_info() -> dict:
    """The environment answering: engine version, location, interpreter, data version, plugins.

    Two environments with diverged plugin versions (the editor's LSP, the agent's MCP)
    answer differently on the same file - this names which one is talking. `location` is the
    directory the engine is imported from, site-packages or a source checkout: a worktree, an
    editable checkout and a release print the same version, and one interpreter runs the first
    two.

    `engine_on_disk` is the version the installation on disk declares now. This tool answers
    even when it differs from `engine`, and then it carries `stale`: the others refuse until the
    server is restarted, since the modules it would load next are from another version. The
    same holds when the engine's code files changed on disk under the same number (reason
    `sources`), and when a platform data file the server read changed, appeared or vanished
    since (reason `data`: `changed` lists the files under `root`, each "modified", "added" or
    "removed", and `loaded` and `on_disk` name the data versions). The refusal of a tool the
    CLI can run (lint_paths, lint_source, baseline_prune, list_rules, translate_*,
    meta_fold_comments and the readers meta_project_info, meta_object_info,
    meta_localization_info, meta_component_tree, meta_resource_references,
    meta_unused_resources) carries `cli`: the command line of the same call for a POSIX shell
    (Git Bash on Windows), which runs this server's interpreter on the code and the data now on
    disk. A
    reader's command prints the tool's data without the `root` and `file` the tool repeats.
    `cli_note` names the file the command reads data from - the text of lint_source, the inline
    edits of translate_set.

    `plugins` are the plugins this server loaded at start, `plugins_on_disk` the ones installed
    now. When those differ, `stale` names both (reason `plugins`, with the `changed`
    distributions): the other tools run on the loaded rules and carry the same `stale` in their
    answers until the server is restarted.
    """
    info = environment.snapshot()
    info["engine_on_disk"] = freshness.disk_version()
    try:
        info["plugins_on_disk"] = plugins.on_disk()
    except Exception as exc:  # noqa: BLE001 - the diagnostic tool answers whatever the disk is like
        info["plugins_on_disk"] = {"error": f"{type(exc).__name__}: {exc}"}
    found = freshness.call_state()  # what the other tools refuse over
    if found is not None:
        info["stale"] = {**found, "message": freshness.refusal(found)}
        return info
    found = freshness.plugins_state()
    if found is not None:
        info["stale"] = {**found, "message": i18n.t(
            "freshness.plugins-warning", state=freshness.describe(found))}
    return info


def _baseline_of(settings: CheckSettings, files: list[Path]) -> Path | None:
    """The baseline one project root is judged by: the one named (by the caller or its CI
    job), else the project's own above its files; None when the baseline is turned off."""
    if settings.no_baseline:
        return None
    return Path(settings.baseline) if settings.baseline else baseline_data.discover(files)


def _through_baseline(
    diags: list, found: Path | None, rules: set[str], asked: list[Path],
    accepted: list | None = None, reach: list[Path] | None = None,
    nested: list[Path] | None = None,
) -> tuple[list, dict]:
    """The findings the baseline leaves, plus the summary keys describing what it took.

    Written as a helper rather than inline so the tool can name its parameter `baseline`
    without shadowing the module it needs.

    `rules` is what this server actually carries: a plugin older than the one CI runs knows
    fewer rules, and without the set their entries were reported as stale - the two answered
    differently about one baseline. `asked` is what the caller named: the entries of other
    files are out of this run's reach, and a request for two files used to be answered with
    the whole baseline called stale. `reach` is what the call named for every project root
    this baseline judges (cli.shared_reach): an entry another root of the call checked is not
    "not checked". `nested` are the roots of the call inside this one (cli.nested_roots): the
    entries of their files are theirs, never stale here.
    """
    if found is None:
        return diags, {}
    data = baseline_data.load(found)
    roots = baseline_data.roots_of(asked, found.parent)
    reworded: list[dict] = []
    kept, suppressed, unused, stale = baseline_data.apply(
        diags, data, found.parent, rules, roots, accepted=accepted, reworded=reworded,
    )
    stale, allowed = without_nested(stale, found.parent, nested or [])
    unused -= allowed
    summary = {
        "baseline": str(found),
        "baselined": suppressed,
        "baseline_unused": unused,
        "baseline_stale": len(stale),
        # NAMED, not just counted, exactly as the CLI json names them: a summary saying
        # "baseline_stale: 9" and nothing else left the reader to take the file apart with
        # a script of their own, sorting the entries by the prose of their `reason`.
        "baseline_stale_entries": stale,
    }
    joint = roots if reach is None else baseline_data.roots_of(reach, found.parent)
    not_checked = baseline_data.not_checked_entries(data, rules, joint)
    if not_checked:
        split = baseline_data.not_checked_split(not_checked)
        summary["baseline_not_checked"] = len(not_checked)
        summary["baseline_not_checked_rules"] = split["rules"]
        summary["baseline_not_checked_paths"] = split["paths"]
    if reworded:
        # Held under an earlier wording of the rule, exactly as the CLI json names them.
        summary["baseline_reworded"] = len(reworded)
        summary["baseline_reworded_entries"] = reworded
    return kept, summary


# Paths. The server's working directory is where the CLIENT started it, not where the caller
# works: a session in a git worktree that passed `vendor/app/Main` had its files created in
# the main checkout, and the answer's relative paths looked right. So every meta_* tool, and
# lint_paths with them, takes `root` - the caller's project or repository root - resolves
# relative paths against it (an absolute path stands as it is) and answers with absolute
# paths plus the root they were counted from, so the two trees can be told apart without a
# find. Without `root` the server's own working directory serves, as before. The tools whose
# operand IS a root (project_info, add_form, rename_object ...) take it as their first,
# required parameter; the tools addressing a file take it as the optional last one.

_ROOT_NOTE = (
    "root – the caller's project or repository root, an absolute path: relative paths above\n"
    "resolve against it, and the answer names it as `root` next to absolute file paths.\n"
    "Without it the server's own working directory serves, which for a session started\n"
    "elsewhere (a git worktree) is another checkout - so pass it."
)


def _documents_root(fn):
    """Append the shared note on `root` to a tool description.

    FastMCP reads __doc__ when @mcp.tool() registers the function, so this decorator sits
    under it; the note is one text for the whole family rather than a copy per tool.
    """
    fn.__doc__ = f"{(fn.__doc__ or '').rstrip()}\n\n{_ROOT_NOTE}\n"
    return fn


def _base(root: str | None) -> Path:
    """The directory relative paths resolve against: the caller's root, else the server's cwd."""
    return Path(os.path.abspath(root)) if root else Path.cwd()


def _under(base: Path, path: str | Path | None) -> Path | None:
    """`path` against the base; an absolute path stands as it is, an absent one stays absent."""
    if path is None or path == "":
        return None
    return Path(os.path.normpath(os.path.join(base, path)))


@mcp.tool()
@_documents_root
def lint_paths(
    paths: list[str],
    select: list[str] | None = None,
    ignore: list[str] | None = None,
    enable: list[str] | None = None,
    baseline: str | None = None,
    no_baseline: bool = False,
    root: str | None = None,
    as_ci: bool = False,
    as_ci_job: str | None = None,
    compact: bool = False,
    fix: bool = False,
    as_ci_full: bool = False,
    compare: str | None = None,
    list_info: bool = False,
    brief: bool = False,
    as_ci_file: str | None = None,
    since: str | None = None,
) -> dict:
    """Check files/directories on disk.

    paths       - list of paths (.xbsl/.yaml files or directories, traversed recursively);
    select      - limit the rule set (id or tier letter A/B/C/D);
    ignore      - exclude rules;
    enable      - add a rule that is OFF by default ON TOP of the defaults (the CLI --enable);
                  `select` answers with that rule ALONE, this one with everything plus it -
                  the way a project asks for its translation gaps or its typography;
    baseline    - a baseline file to apply; without it the project's own `.xbsllint-baseline`
                  is looked up above the checked files, exactly as the CLI does;
    no_baseline - report the frozen findings too;
    fix         - apply unambiguous formatting and code fixes on disk, only outside the
                  baseline; default false. Rechecks after each pass and reports remaining
                  findings, with summary.fixed and summary.files_changed;
    as_ci       - check with the rule set the project's CI job runs: the --select/--ignore/
                  --enable flags, the --other-system names and the baseline of the xbsl
                  command in `.gitlab-ci.yml`
                  (or a GitHub workflow) next to the project, ADDED to whatever this call
                  asks for. This is what a preflight needs - a project turns rules on in its
                  pipeline, and a run without them calls clean what the job fails on. The
                  summary normally carries `as_ci`: the file and the job, the include the command
                  stands in, the root of the checkout, the set as data (select/ignore/enable/
                  baseline) and as one sentence (flags), the other jobs and the includes left
                  unread. The CLI `--format json` answers with the same record. When there is
                  no such file, or no xbsl command in it, the answer is {"error"} rather than
                  a quieter verdict;
    since       - show findings in files changed since the merge base with this Git revision.
                  The check reads the whole requested tree and counts other findings in summary.since.
    as_ci_file  - path to a CI file relative to root, or absolute. Implies as_ci.
                  Use it to apply the job's rules to a tree in another directory.
    as_ci_job   - WHICH job of that file to take (implies `as_ci`). A pipeline runs the
                  linter twice as soon as the project checks a second tree - the sources in
                  one job, what `translate` wrote in another - and those judge different
                  sets. Without a name the first command wins and `as_ci.jobs` names the
                  others; a part of the name is enough when only one job fits;
    compact     - drop `summary.by_file`; keep counts, `errors` - the full records of the
                  error-level findings - and, findings permitting, the findings themselves.
                  Up to report.COMPACT_FINDINGS_LIMIT (10) findings, `findings` lists them
                  one line each ("path:line rule - message"); past it `findings` is left out
                  and `findings_hint` says how many there are and how to read them (call
                  again without `compact`, or narrow `paths`/`select`) - the text of every
                  finding is what a full answer costs: several hundred characters each, tens
                  of thousands over one project run, when the question was only whether the
                  tree is clean. `summary.as_ci`, when present, narrows to one line,
                  {"adopted": true, "brief": ...}: the file relative to the checkout, the job,
                  the flags with a long list counted ("--enable ×10"), the jobs not taken and
                  the includes left unread. A call with `select` asks about a few rules, and
                  it gets the same line without `compact`: the record of a long pipeline ran
                  to two kilobytes over an answer of two findings. The info-level findings
                  are counted, not listed: `info_hint` gives their number and rules, and they
                  do not count towards the limit - a project keeps a few of them on purpose,
                  and every answer of a session repeated them. The whole answer is held to
                  report.COMPACT_ANSWER_LIMIT (12000) characters of JSON, whatever the run
                  found: past it the lists that grow with the run are cut from their end -
                  the stale and reworded baseline entries first, then `findings`, the
                  `errors` records, the records of the project roots and `by_rule` - and
                  `truncated` names every list cut, {shown, total}, while `truncated_hint`
                  says how to read the whole answer (without `compact`, with narrower
                  `paths`/`select`, or the CLI `--format json --out FILE`). The counts are
                  never cut;
    brief       - omit the CI configuration from the summary, including per-project records.
                  The check still uses the CI job and returns all diagnostics unless
                  `compact` or `compare` changes their format;
    as_ci_full  - keep the full `as_ci` record with `brief`, `compact` or `select`;
    list_info   - with `compact`, list the info-level findings with the rest;
    compare     - a file that keeps the run for the next call; the CLI `--compare` reads and
                  writes the same file. The first call saves the run and answers
                  `compare: {file, compared: false}`. Every next call compares with the saved
                  run, saves this run over it and answers with the changes in place of the
                  findings: `appeared` and `disappeared` count them, `rules` holds a row per
                  changed rule {rule, files, findings, appeared, disappeared} (files and
                  findings of this run), `findings` lists the changed findings as records
                  {path, line, col, rule, message} under `appeared` and `disappeared`, and
                  `not_compared` names the parts only one of the two runs checked, {part:
                  paths|rules, only_in: saved|current, names, findings}. A path is matched by
                  the folder it names, then by its spelling: a relative and an absolute path of
                  one folder compare, and so does one relative path under two worktrees. With
                  `compact` past 10 changes `findings` gives way to `findings_hint` (the whole
                  list stays in the file under `changes` until the next call) and a list of
                  names stops at 5, with `more` counting the rest. A file that holds no saved
                  run, or a run saved in another language, is refused before the check;
    A path inside a project pulls the whole project in as context (the cross-file rules need
    it), the diagnostics are reported for the requested paths only.
    Paths of several project roots - folders holding a project descriptor; two worktrees of
    one project are two roots - are never checked as one project: each root is checked the
    way a call of its own would check it, with its own project context, its own baseline and,
    with `as_ci`, the CI job of its own checkout. The answer keeps its shape and counts the
    findings of all the roots, and `summary.projects` holds a record per root: `project`
    (the root folder, null for the sources outside every project), its own `files`,
    `diagnostics`, `errors`, `warnings`, `by_rule` and `by_severity`, and its baseline, CI-job
    and fix keys, which then leave the top of the summary.
    Returns {diagnostics: [...], summary: {...}} (with `compact`: {summary, errors, findings}
    or {summary, errors, findings_hint} past the limit, and `info_hint` when info findings
    were left out; with `compare`: {summary, compare},
    the summary shaped by `compact` as usual). The summary counts the findings by
    rule (`by_rule`), by file (`by_file`, the same absolute paths the diagnostics carry) and
    by severity (`by_severity`, all three levels named).
    When a baseline applied, the summary also
    carries `baseline` (the file), `baselined` (findings it suppressed), `baseline_unused`
    and `baseline_stale`, so "clean" here means the same as it does in a terminal and in CI.
    The stale entries are also NAMED, in `baseline_stale_entries`: {path, rule, message,
    count, reason} each - `baseline_prune` removes exactly these.
    Entries this server could not judge - their rule is not in its set (an older plugin, a
    narrower selection) or their file is not among the requested paths - are counted apart
    as `baseline_not_checked` (split into `_rules` and `_paths`) and are NOT called stale.
    The summary also names what judged: `engine`, `plugins` (with versions) and `rules`
    {active, total, plugin} - the first place two environments disagreeing about one tree
    differ.
    """
    base = _base(root)
    asked = [str(_under(base, p)) for p in paths]
    named = _under(base, baseline)
    ci_file = _under(base, as_ci_file)
    unknown = unknown_selectors(_as_set(select))
    if unknown:
        return {"error": i18n.t("cli.unknown-selectors", selectors=", ".join(unknown))}
    narrow = bool(select)  # the caller's own selection, before the job adds its set
    include_as_ci = not brief or as_ci_full
    own = CheckSettings(select, ignore, enable, None, str(named) if named else None, no_baseline)
    changed = None
    if since is not None:
        if fix or compare is not None:
            return {"error": i18n.t("cli.since-conflict", flag="fix" if fix else "compare")}
        try:
            changed = lint_scope.changed_paths(asked or [str(base)], since)
        except ValueError as exc:
            return {"error": str(exc)}
    parts = split_by_project(asked)
    checks: list[_RootCheck] = []
    for part in parts:
        job = None
        settings = own
        if as_ci or as_ci_job or ci_file:
            # The job of the root's own checkout: two worktrees keep two pipeline files, and
            # the baseline the first one names would judge the files of the second.
            try:
                job = cijob.find(part.asked, str(ci_file) if ci_file else None, job=as_ci_job)
                unknown = unknown_selectors(set(job.select))
                if unknown:
                    raise cijob.CiLintError(
                        i18n.t("cli.unknown-selectors", selectors=", ".join(unknown)),
                    )
            except cijob.CiLintError as exc:
                refusal = {"error": str(exc)}
                if len(parts) > 1:
                    refusal["project"] = str(part.root) if part.root is not None else None
                return refusal
            settings = own.with_job(job)
        checks.append(_RootCheck(part, job, settings))
    state = _under(base, compare)
    saved = None
    if state is not None:
        # Read before the check, as the CLI does: a file that cannot be compared with is
        # refused before the check spends its time on a result with nowhere to go.
        try:
            saved = rundiff.load(state, i18n.current_lang())
        except rundiff.RunStateError as exc:
            return {"error": str(exc)}
    for check in checks:
        check.run(fix)
    reach = shared_reach([(check.part, check.baseline) for check in checks])
    for check in checks:
        check.diags, check.extra = _through_baseline(
            check.diags, check.baseline, {r.id for r in check.active},
            [Path(p) for p in check.part.asked], accepted=check.accepted,
            reach=reach.get(check.baseline.resolve()) if check.baseline is not None else None,
            nested=nested_roots(check.part, parts),
        )
    change = None
    if changed is not None:
        total = sum(len(check.diags) for check in checks)
        files = [path for check in checks for path in check.part.counted]
        for check in checks:
            check.diags = lint_scope.filter_diagnostics(check.diags, changed)
        change = lint_scope.counts(since, changed, files, total, sum(len(check.diags) for check in checks))
    if len(checks) == 1:
        (check,) = checks
        diags, active, chosen = check.diags, check.active, check.chosen
        payload = report.report(diags, len(check.part.counted))
        payload["summary"].update(environment.provenance(active))
        payload["summary"].update(check.extra)
        payload["summary"].update(check.fix)
        payload["summary"]["root"] = str(base)
        if check.job is not None and include_as_ci:
            payload["summary"]["as_ci"] = _as_ci_record(check.job, as_ci_job, narrow, as_ci_full)
    else:
        # Every root checked on its own, the answer counting them all: the records that
        # belong to one root - its baseline, its job, its fixes - stand in its own entry.
        diags = [d for check in checks for d in check.diags]
        carried = {rule.id for check in checks for rule in check.active}
        active = [rule for rule in RULES if rule.id in carried]
        chosen = checks[0].chosen
        payload = report.report(diags, sum(len(check.part.counted) for check in checks))
        payload["summary"].update(environment.provenance(active))
        if fix:
            payload["summary"].update({
                key: sum(check.fix.get(key, 0) for check in checks)
                for key in ("fixed", "files_changed")
            })
        payload["summary"]["root"] = str(base)
        payload["summary"]["projects"] = [
            check.record(as_ci_job, narrow, as_ci_full, include_as_ci=include_as_ci)
            for check in checks
        ]
    if change is not None:
        payload["summary"]["since"] = change
    if state is not None:
        return _compared(payload, diags, paths, base, state, saved, active, chosen,
                         compact=compact, as_ci_full=as_ci_full)
    if compact:
        return report.fit(report.compact(payload, as_ci_full=as_ci_full, list_info=list_info))
    return payload


def _as_ci_record(job: cijob.CiLint, as_ci_job: str | None, narrow: bool,
                  as_ci_full: bool) -> dict:
    """The CI job a check adopted, as the summary names it.

    The shared record: the file and the job, the rule set as data and as the sentence a
    terminal prints, the jobs NOT taken (an agent comparing its verdict with a red pipeline has
    to know which of them it reproduced), where the command actually stands when an `include:`
    brought it, and the includes nobody fetched. A call with its own `select` gets it as one
    line (report.compact_as_ci) unless `as_ci_full` asks for the record.
    """
    record = job.as_dict(hint=not as_ci_job)
    return report.compact_as_ci(record) if narrow and not as_ci_full else record


class _RootCheck:
    """One project root of a `lint_paths` call: what it is checked by and what it found."""

    def __init__(self, part: ProjectPart, job: cijob.CiLint | None,
                 settings: CheckSettings) -> None:
        self.part, self.job, self.settings = part, job, settings
        self.chosen = (_as_set(settings.select), _as_set(settings.ignore),
                       _as_set(settings.enable))
        self.active = active_rules(*self.chosen)
        self.baseline = _baseline_of(settings, part.counted)
        self.diags: list = []
        self.fix: dict = {}
        self.accepted: list | None = None
        self.extra: dict = {}

    def run(self, fix: bool) -> None:
        """Check the root, or fix it: the findings before its baseline."""
        from xbsl.rules import comment_names

        part, (select, ignore, enable) = self.part, self.chosen
        # The systems the job declares hold for this root only: the server answers for many
        # projects in one process.
        with comment_names.other_systems(self.settings.systems or ()):
            if fix:
                from xbsl import fixer

                self.diags, self.fix, self.accepted = fixer.fix_paths(
                    part.files, select=select, ignore=ignore, enable=enable,
                    requested=part.requested, baseline_path=self.baseline,
                )
            else:
                self.diags = _filter_requested(
                    run(part.files, select=select, ignore=ignore, enable=enable,
                        context=_context_of(part.files, part.requested)),
                    part.requested,
                )

    def record(self, as_ci_job: str | None, narrow: bool, as_ci_full: bool,
               *, include_as_ci: bool) -> dict:
        """The entry of the root in `summary.projects`."""
        entry = report.project_record(self.part.root, self.diags, len(self.part.counted))
        entry.update(self.extra)
        entry.update(self.fix)
        if self.job is not None and include_as_ci:
            entry["as_ci"] = _as_ci_record(self.job, as_ci_job, narrow, as_ci_full)
        return entry


def _compared(
    payload: dict, diags: list, paths: list[str], base: Path, state: Path,
    saved: rundiff.Run | None, active: list, chosen: tuple, *, compact: bool,
    as_ci_full: bool,
) -> dict:
    """The answer of `lint_paths` with `compare`: the summary and the changes, the run saved.

    The steps of the CLI `--compare`. The run keeps the paths as the caller gave them, with
    their folders resolved against the root. It is compared with the saved run and saved
    over it before the answer is built: an answer must not report a comparison whose run the
    next call will not find.
    """
    carried = {rule.id for rule in active}
    now = rundiff.record(
        diags, paths, base=base, checked=payload["summary"]["files"],
        lang=i18n.current_lang(),
        selection={name: sorted(values) if values else None
                   for name, values in zip(("select", "ignore", "enable"), chosen)},
        rules={rule.id: rule.id in carried for rule in RULES}, engine=__version__,
    )
    changes = rundiff.compare(saved, now) if saved is not None else None
    try:
        rundiff.save(state, now, changes)
    except OSError as exc:
        return {"error": i18n.t("rundiff.save-failed", path=state, error=exc)}
    summary = payload["summary"]
    answer = {
        "summary": report.compact_summary(summary, as_ci_full=as_ci_full) if compact else summary,
        "compare": rundiff.compare_record(changes, now, diags, path=str(state), compact=compact),
    }
    return report.fit(answer) if compact else answer


@mcp.tool()
@_documents_root
def baseline_prune(
    paths: list[str],
    select: list[str] | None = None,
    ignore: list[str] | None = None,
    enable: list[str] | None = None,
    baseline: str | None = None,
    dry_run: bool = False,
    root: str | None = None,
) -> dict:
    """Remove the baseline entries this run no longer needs (the CLI `--prune-baseline`).

    An entry is stale when its finding is gone - the code was fixed, the rule changed, the
    file moved. Removing it is a DELIBERATE act, never a by-product of a check: this tool
    is the only place where an ordinary lint call cannot touch the file.

    paths / select / ignore / enable / baseline - as in `lint_paths`; the rule set and the
    requested paths decide what may be judged at all. Entries of a rule this server does not
    carry, and of files outside the requested paths, are NOT stale and are left alone -
    pruning after a narrow run would drop the record of a debt nobody looked at.
    dry_run - report what would go and leave the file untouched.

    Paths of several project roots are checked each on its own, as `lint_paths` checks them,
    and the file they are pruned from is one: roots that keep baselines of their own - two
    worktrees - are pruned one call each, and a call over them is refused with the files named.

    Returns {baseline, stale, removed: [{path, rule, message, count, reason}], written,
    not_checked}. `reason` is the sentence a human wrote about the exclusion - it is
    reported back before it disappears; the file's own order and format survive the rewrite
    (it is committed, and a reordered rewrite is an unreadable diff).
    """
    base = _base(root)
    asked = [str(_under(base, p)) for p in paths]
    named = _under(base, baseline)
    parts = split_by_project(asked)
    if named is not None:
        found = Path(named)
    else:
        found_files = baselines_of(parts)
        if len(found_files) > 1:
            return {"error": i18n.t("cli.baseline-several",
                                    paths=", ".join(str(p) for p in found_files)),
                    "root": str(base)}
        found = found_files[0] if found_files else None
    if found is None:
        return {"error": i18n.t("cli.baseline-none-to-extend"), "root": str(base)}
    chosen = (_as_set(select), _as_set(ignore), _as_set(enable))
    diags = [
        d for part in parts
        for d in _filter_requested(
            run(part.files, select=chosen[0], ignore=chosen[1], enable=chosen[2],
                context=_context_of(part.files, part.requested)),
            part.requested,
        )
    ]
    data = baseline_data.load(found)
    rules = {r.id for r in active_rules(*chosen)}
    roots = baseline_data.roots_of([Path(p) for p in asked], found.parent)
    _kept, _suppressed, _unused, stale = baseline_data.apply(
        diags, data, found.parent, rules, roots,
    )
    written = bool(stale) and not dry_run
    if written:
        baseline_data.save(found, baseline_data.without_entries(data, stale))
    return {
        "baseline": str(found),
        "stale": len(stale),
        "removed": stale,
        "written": written,
        "not_checked": len(baseline_data.not_checked_entries(data, rules, roots)),
        "root": str(base),
    }


@mcp.tool()
def lint_source(
    filename: str | None = None,
    content: str | None = None,
    select: list[str] | None = None,
    ignore: list[str] | None = None,
    path: str | None = None,
) -> dict:
    """Check in-memory content (e.g. before writing the file).

    filename - name with an extension (.xbsl/.yaml); sets the kind and appears in positions
               (`path` is accepted as an alias for `filename`);
    content  - the source text.
    Only per-file rules run (cross-file rules need the whole project).
    """
    target, error = _resolve_param("filename", filename, path=path)
    if error:
        return {"error": error}
    if content is None:
        return {"error": i18n.t("mcp.param-required-single", param="content")}
    assert target is not None
    src = load_text(target, content)
    chosen = (_as_set(select), _as_set(ignore))
    diags = run_sources([src], select=chosen[0], ignore=chosen[1], scopes=("file",))
    payload = report.report(diags, 1)
    payload["summary"].update(
        environment.provenance([r for r in active_rules(*chosen) if r.scope == "file"]),
    )
    return payload


def _page_as_text(
    doc_id: str | None,
    brief: bool = False,
    section: str = "",
    corpus: str = docs.CORPUS_ELEMENT,
) -> dict:
    """A documentation page as plain text (not HTML) in the shape asked for - whole, brief, or one section.

    Whole: the record with the article as `text`. Brief: the record without the url and the
    text, a `summary` (the opening of the description) and the `sections` names instead - the
    page of a type runs to thousands of characters, and "which page is it and what is it about"
    does not need them. A `section` (the title compared case-insensitively, the English name
    of a standard section accepted) answers with the record, the matched `section` and the
    text of that section alone; an unknown one answers with an error and the names to choose
    from rather than with nothing. `section` wins over `brief`. Empty object without a page.
    """
    if not doc_id:
        return {}
    selected = docs._normalize_corpus(corpus)
    page = (
        docs.page(doc_id)
        if selected == docs.CORPUS_ELEMENT
        else docs.page(doc_id, corpus=selected)
    )
    if page is None:
        return {}
    page = dict(page)
    html = page.pop("html") or ""
    if section:
        found = docs.find_section(html, section)
        if found is None:
            return {
                "error": i18n.t("docs.section-not-found", section=section),
                "id": page.get("id"),
                "sections": [title for title, _ in docs.sections(html)],
            }
        page["section"], body = found
        page["text"] = docs.plain_text(body)
        return page
    if brief:
        page.pop("url", None)
        page["summary"] = docs.summarize(html)
        page["sections"] = [title for title, _ in docs.sections(html)]
        return page
    page["text"] = docs.plain_text(html)
    return page


@mcp.tool()
def docs_search(query: str, limit: int = 10, corpus: str = "element") -> list[dict] | dict:
    """Full-text search over the 1C:Element and 1C:Element.Script documentation.

    Covers stdlib types, their methods, properties, parameters and language guides.
    `corpus` chooses which documentation to search: `"element"` (default, 1C:Element platform),
    `"script"` (1C:Element.Script standalone scripting language), or `"all"` (both corpora,
    with each hit tagged by `"corpus"`). Hits from `"script"` carry the `script:` id prefix
    and can be passed directly to `docs_page` without repeating `corpus`.

    Returns ranked hits (best first): id, title, qualified name, kind, availability and a text
    snippet. Empty list if the selected docs data is not installed.

    A multi-word query answers with the pages carrying every word; when no page carries them
    all, it relaxes to the pages carrying the most of them - so asking in a phrase is safe.
    """
    try:
        selected = docs._normalize_corpus(corpus)
        if selected == docs.CORPUS_ELEMENT:
            return docs.search(query, limit=limit)
        return docs.search(query, limit=limit, corpus=selected)
    except ValueError as exc:
        return {"error": str(exc)}


@mcp.tool()
def docs_page(
    id: str,
    brief: bool = False,
    section: str = "",
    corpus: str = "element",
) -> dict:
    """Read a documentation page by its id (obtained from docs_search or docs_symbol).

    Supports both 1C:Element (`corpus="element"`, default) and 1C:Element.Script
    (`corpus="script"`, or `"all"`). A `script:`-prefixed id from `docs_search` or
    `docs_symbol` opens from 1C:Element.Script automatically without repeating `corpus`.

    Returns id, kind, title, qualified name, availability and the article as plain text.
    Empty object if there is no such page (or the docs data is not installed).

    The whole article is for reading the page; for a type it runs to thousands of characters
    (the constructors, every property, the inherited lists). When the question is smaller,
    ask for less. `brief=True` answers with the head alone: the same fields, a `summary` (the
    opening of the description) and the `sections` names instead of the text - "which page is
    it and what is it about". `section="Properties"` answers with the head plus the text of
    that one section - "what type does the property have": the title is compared
    case-insensitively, and the English names of the standard sections (Description,
    Constructors, Properties, Methods, Events, Examples, Inherited methods, ...) are taken as
    well as the pages' own Russian headings. An unknown section answers {"error", "id",
    "sections"} so the next call can pick a real one; `section` wins over `brief`.
    """
    try:
        return _page_as_text(id, brief=brief, section=section, corpus=corpus)
    except ValueError as exc:
        return {"error": str(exc)}


def _member_as_text(name: str, corpus: str = docs.CORPUS_ELEMENT) -> dict:
    """A MEMBER by name: the page of the type that declares it, that member's block as text.

    A member has no page of its own, so `docs.for_symbol` answers with nothing for one - and
    the tool used to stop there, which left the semantics of an argument to be learned from a
    failed deploy. A name several types declare is not guessed at: the answer names them and
    how to ask again. `Type.Member` narrows, and a type that only INHERITS the member narrows
    to the ancestor that declares it - that is where the documentation is.
    """
    selected = docs._normalize_corpus(corpus)
    found = (
        docs.member_doc(name)
        if selected == docs.CORPUS_ELEMENT
        else docs.member_doc(name, corpus=selected)
    )
    if not found:
        return {}
    owners = found.get("owners")
    if owners:
        return {
            "member": found["member"],
            "owners": owners,
            "note": i18n.t("docs.member-of-many", member=found["member"], count=len(owners),
                           owner=min(owners, key=len)),
        }
    page = dict(found["page"])
    page.pop("html", None)
    page["member"] = found["member"]
    page["section"] = found["section"]
    page["text"] = docs.plain_text(found["block"])
    return page


@mcp.tool()
def docs_symbol(
    name: str | None = None,
    brief: bool = False,
    section: str = "",
    corpus: str = "element",
    symbol: str | None = None,
) -> dict:
    """Find the documentation of a symbol by name - a TYPE ("Array", "Query") or a MEMBER
    of one ("Substring", "String.Find") in 1C:Element or 1C:Element.Script.

    `symbol` is accepted as an alias for `name`.
    `corpus` chooses `"element"` (default, 1C:Element platform), `"script"`
    (1C:Element.Script), or `"all"` (1C:Element first, then 1C:Element.Script).

    A type answers with its page, in the same shape as docs_page and with the same `brief`
    and `section` modes: the whole page is for reading it, `brief=True` for "which page is it
    and what is it about", `section="Properties"` (or another standard section, the pages'
    Russian heading works too) for one question about it.

    A member has no page of its own - it is documented inside the type or guide section that
    defines it - and answers with that page's record plus `member`, `section`, and the `text`
    of that member alone. `brief` and the requested `section` do not apply there, because the
    returned block already has one member's documentation. A member several types declare
    answers {"member", "owners", "note"} instead of guessing: ask again as "Type.Member",
    or read type_members.

    Either spelling of a name works (`Array`, `Substring`). It does not guess - when nothing
    matches, the answer is an empty object and docs_search is the way to candidates.
    """
    target, error = _resolve_param("name", name, symbol=symbol)
    if error:
        return {"error": error}
    assert target is not None
    try:
        selected = docs._normalize_corpus(corpus)
        page_id = (
            docs.for_symbol(target)
            if selected == docs.CORPUS_ELEMENT
            else docs.for_symbol(target, corpus=selected)
        )
        if page_id:
            return _page_as_text(page_id, brief=brief, section=section, corpus=selected)
        return _member_as_text(target, corpus=selected)
    except ValueError as exc:
        return {"error": str(exc)}


@mcp.tool()
def type_members(
    name: str | None = None,
    type: str | None = None,
    type_name: str | None = None,
) -> dict:
    """Members of a stdlib type in one compact answer: what can follow the dot and what
    the calls return.

    Returns {type, properties, methods: {name: return-type root or null}, facets?} - much
    cheaper than reading the full docs page when only the member list matters. `name`
    takes both name forms (Массив / Array) and entity facets (ДвоичныйОбъект.Ссылка);
    for an aggregate the `facets` list names its record/reference types. `type` and
    `type_name` are accepted as aliases for `name`. An unknown name
    returns {"error", "close_matches"}.
    """
    target, error = _resolve_param("name", name, type=type, type_name=type_name)
    if error:
        return {"error": error}
    assert target is not None
    try:
        catalog = dataset.load_json("stdlib.json")
    except dataset.DatasetError:
        return {"error": "данные Элемента не установлены"}
    facet_members = catalog.get("facet_members") or {}
    members = {**(catalog.get("type_members") or {}), **facet_members}
    rec = members.get(target)
    if rec is None:
        return {
            "error": f"тип '{target}' не найден в каталоге stdlib",
            "close_matches": difflib.get_close_matches(target, members, n=5, cutoff=0.6),
        }
    returns = (catalog.get("member_types") or {}).get(target, {})
    out = {
        "type": target,
        "properties": rec.get("properties", []),
        "methods": {m: returns.get(m) for m in rec.get("methods", [])},
    }
    facets = sorted(k for k in facet_members if k.startswith(target + "."))
    if facets:
        out["facets"] = facets
    return out


@mcp.tool()
def ui_schema(component: str | None = None, brief: bool = False, property: str | None = None) -> dict:
    """The interface component ui schema (the visual designer's palette and typed properties).

    Without arguments - the catalog: every component with its package, an abstract flag
    (no constructor: cannot be inserted from the palette), a container flag (the props
    carry a slot Содержимое - a wrap/drop target) and a one-line doc, WITHOUT property
    lists. With `component` - the full schema of that component: properties with value
    type unions, resolved enum values, event handler signatures, slot flags (the
    property accepts components/commands), two-way binding metadata, doc snippets and documented defaults, plus
    "enums" - the value lists of the enumerations referenced by the property unions; an
    unknown name yields close_matches. {"available": false} when the ui schema dataset
    is not generated (tools/extract_uischema.py).

    Names the palette does not carry are answered too - a command (ОбычнаяКоманда), a
    command interface fragment, ЭлементСпискаЗначений: their properties come from the
    compiler's metamodel or from the type catalog, and such a record says `source` (plus
    `metadata_kind` when the name is an element kind, the view metadata_schema serves).

    The full schema of a big component costs thousands of tokens; when the question is
    "does property X exist / what values does enum Y take", pass `brief=true` - one line
    per property (the type union with enum values inline, nullable/slot markers, event
    signatures). One property in full - `property="Имя"` (overrides `brief`).
    """
    if component and property:
        return uischema.component_property(component, property)
    if component and brief:
        return uischema.component_brief(component)
    if component:
        return uischema.component(component)
    return uischema.catalog()


def _enum_modes(enums: dict[str, list[str]]) -> dict[str, dict[str, dict[str, str]]]:
    """{enumeration: {value: {"since", "until"}}} of the values the platform limits to some
    compatibility modes - the others are in every mode and are not repeated here."""
    out: dict[str, dict[str, dict[str, str]]] = {}
    for name, values in enums.items():
        for value in values:
            since, until = metamodel.enum_value_modes(name, value)
            limits = {**({"since": since} if since else {}), **({"until": until} if until else {})}
            if limits:
                out.setdefault(name, {})[value] = limits
    return out


@mcp.tool()
def metadata_schema(
    kind: str | None = None,
    sections: list[str] | None = None,
    names: list[str] | None = None,
) -> dict:
    """The properties a configuration element of a kind (ВидЭлемента) may declare.

    Without arguments - the kinds the metamodel covers. With `kind` - its properties, each
    with a value kind (boolean | number | string | enum | type | block | list), the declared
    type, the platform default, the version it appeared in and the alternate spellings the
    compiler still accepts, plus "enums" - the values of the enumerations they reference - and
    "enum_modes" - the values a compatibility mode limits: `since` is the mode a value
    appeared in, `until` the last mode that has it. Hold them against the compatibility mode
    of the project: a value outside its modes is not one to write.
    `block` and `list` are the nested structures (КонтрольДоступа, Реквизиты), written as
    yaml blocks rather than a scalar. Use it before writing an element yaml by hand:
    it answers "what else may a Справочник declare" without guessing.

    An item of a collection is asked for by its path: `sections` are the collection keys from
    the root down (["Реквизиты"], ["ТабличныеЧасти", "Реквизиты"]) and `names` are the `Имя`
    of the item on each level. The name matters where the platform dispatches by it - the
    built-in `Код`, `Наименование` and `Владелец` of a Справочник have classes of their own,
    so their properties differ from an ordinary attribute's.
    {"available": false} when the metamodel dataset is not generated
    (tools/extract_metamodel.py).
    """
    if not metamodel.available():
        return {"available": False}
    if not kind:
        return {"available": True, "kinds": list(metamodel.kinds())}
    cls = metamodel.class_for_kind(kind)
    if sections:
        path = tuple(zip(sections, list(names or []) + [None] * (len(sections) - len(names or []))))
        cls = metamodel.item_class(kind, path)
        if not cls:
            return {"available": True, "kind": kind, "props": {}}
        props = metamodel.properties_of_class(cls)
    elif cls is None and metamodel.has_class(kind):
        # The name of a descriptor CLASS instead of an element kind
        # (`ConstantsSetConstantDescriptor`): it is what the answers here call things, so a
        # caller that read it in a previous answer asks with it - and used to get an empty
        # result with no hint that the same properties live under sections=["Константы"].
        cls = kind
        props = metamodel.properties_of_class(cls)
    else:
        props = metamodel.properties(kind)
    enums = {
        name: list(metamodel.enum_values(name))
        for name in {p.get("enum") for p in props.values() if p.get("enum")}
    }
    answer = {
        "available": True,
        "kind": kind,
        "class": cls,
        "props": props,
        "enums": enums,
    }
    dated = _enum_modes(enums)
    if dated:
        answer["enum_modes"] = dated
    if not props:
        # An empty answer has two very different causes - the platform has no such kind, or
        # THESE data files do not know it yet (a server started before the data was
        # regenerated answers from its own copy). The reader cannot tell them apart, so the
        # empty answer names the data it speaks for and the kinds it does know.
        answer["data"] = environment.snapshot()["data"]
        answer["known_kinds"] = list(metamodel.kinds())
    return answer


# --- scaffolding (metadata) ------------------------------------------------------------
#
# The writing tools apply their changes to disk themselves (unlike the LSP surface, where
# the editor applies the edits) and return {root, files, notes, lint}: a file-scope lint of
# the written files ships in the same response, held short - counts, and findings one line
# each (report.short); lint_paths on the files gives the whole report. An operation failure
# is a structured error field, not an exception: that makes branching easier for an agent.
#
def _absolute(payload: dict, base: Path) -> dict:
    """The answer with every file path absolute and the root they were counted from named."""
    for entry in payload.get("files", ()):
        entry["path"] = str(_under(base, entry["path"]))
    for entry in payload.get("renames", ()):
        entry["from"] = str(_under(base, entry["from"]))
        entry["to"] = str(_under(base, entry["to"]))
    if "deletes" in payload:
        payload["deletes"] = [str(_under(base, p)) for p in payload["deletes"]]
    return {"root": str(base), **payload}


def _failed(exc: Exception, base: Path) -> dict:
    return {"error": str(exc), "root": str(base)}


def _apply_and_lint(result: scaffold.ScaffoldResult, base: Path) -> dict:
    written = scaffold.apply_result(result)
    sources = [load(Path(p)) for p in written if is_source_file(Path(p))]
    diags = run_sources(sources, scopes=("file",))
    out = {
        "files": [
            {"path": str(c.path), "created": c.created} for c in result.changes
        ],
        "notes": result.notes + result.details,
        "lint": report.short(diags, len(sources)),
    }
    if result.renames:
        out["renames"] = [
            {"from": str(r.old_path), "to": str(r.new_path)} for r in result.renames
        ]
    return _absolute(out, base)


def _meta(root_dir: Path, op, *args, **kwargs) -> dict:
    # The parameter is not named `base`: a scaffolding operation has a `base` of its own (the
    # base type of an interface component), and one passed by keyword would collide here.
    try:
        return _apply_and_lint(op(*args, **kwargs), root_dir)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, root_dir)


@mcp.tool()
def meta_project_info(root: str, kind: str | None = None, subsystem: str | None = None,
                      brief: bool = False, package: str | None = None,
                      project: str | None = None, reference: bool = False) -> dict:
    """Map the 1C:Element sources under a root: projects, subsystems, packages, objects by kind.

    root - the caller's project or repository root, an absolute path (a relative one is taken
    against the server's working directory, which a session started elsewhere does not
    share); the answer repeats the absolute path read as `root`, and every path in it is
    absolute.
    kind / subsystem / package - list only the objects of that kind (`Catalog`), of that
    subsystem (its packages included) or of that package (`Batches`, or `Warehouse::Batches`;
    a nested package belongs to the one it lies in); brief - leave the list out and answer
    with the counts alone. A real project does not fit here whole (the site sources are 105 KB
    of listing), so ask narrowly: the counts by kind (`object_counts`) come with every answer,
    filtered or not, and `filter` states what was left out.
    project - walk only the projects of that name (`Name` or `Vendor::Name`, as `projects`
    lists them) or the one in that folder (absolute or under root; two checkouts of a project
    share the name). A repository root holds more than the project: a folder of examples next
    to it multiplied one answer sevenfold (3324 objects against 471). An unknown name is an
    error naming the projects found.

    Every object carries `subsystem`, `package` (null at the subsystem root, `P` or `P1::P2`
    inside one) and `namespace` (`Vendor::Project::Subsystem[::Package]` - the prefix of a
    full type name). `packages` goes with the list and follows its filters:
    `{subsystem, package, dir, objects}` for every package a listed object lies in (enclosing
    packages included), `objects` counting the listed objects lying directly in it; brief
    leaves it out together with the objects.

    reference - also answer which object kinds meta_new_object can create
    (`creatable_kinds`), which section kinds meta_add_field accepts per object kind
    (`field_kinds`) and the access methods and rights (`access_methods`,
    `access_kind_rights`). These do not depend on the sources and cost about 4 KB - more than
    a narrow answer itself - so they come only with reference=true or with brief (the
    orienting call). Use before creating objects to pick the directory and to check for name
    clashes.
    """
    base = _base(root)
    try:
        info = scaffold.project_info(base, kind=kind, subsystem=subsystem, brief=brief,
                                     package=package, project=project, reference=reference)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    return {"root": str(base), **info}


@mcp.tool()
def meta_object_info(root: str, name: str | None = None, yaml_path: str | None = None) -> dict:
    """Describe one configuration object: everything needed to write its forms and code.

    Fields (with the standard ones the platform adds: Наименование / Номер+Дата, and for
    registers Период / Регистратор / ВидЗаписи), tabular sections with their own fields,
    hierarchy, existing forms, suggested form layout, subsystem, package (null at the subsystem
    root) and namespace (`Vendor::Project::Subsystem[::Package]`), plus:

    - access - the access-control summary (null means the default administrator access)
      and access_rights - the rights this kind has;
    - access_handlers - whether the object's module declares the access-calculation handler
      (level 1, needed for РазрешенияВычисляются) and ВычислитьРазрешенияДоступаДляОбъектов
      (level 2, needed for РазрешенияВычисляютсяДляКаждогоОбъекта);
    - register - for registers only: register_kind (balances or turnovers), periodicity, and
      needs_record_type - whether a movement needs a receipt/expense direction: only a
      РегистрНакопления of kind Остатки does.

    root - the caller's project or repository root (absolute); a relative yaml_path resolves
    against it, and the answer names the absolute `root` and `path`.
    Pass either the object name (searched under root; ambiguity is an error) or the
    explicit path to its .yaml.
    """
    base = _base(root)
    try:
        info = scaffold.object_info(base, name=name, yaml_path=_under(base, yaml_path))
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    return {"root": str(base), **info}


@mcp.tool()
def meta_new_project(
    root: str,
    vendor: str,
    name: str,
    representation: str | None = None,
    version: str = "1.0.0",
    compatibility: str = "9.0",
    subsystem: str = "Основное",
    library: bool = False,
) -> dict:
    """Scaffold a new 1C:Element project: Проект.yaml, Проект.xbsl and the first subsystem.

    Files land in <root>/<vendor>/<name>/. library=True marks a library project
    (deployable only as an Импорт dependency).
    root - the caller's repository root, an absolute path (a relative one is taken against
    the server's working directory, which a session started elsewhere does not share); the
    answer names it as `root` next to the absolute paths written.

    See also: meta_add_subsystem for the next subsystem, meta_new_object for the first
    objects in it, meta_add_dependency for a library the project uses.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_new_project,
        base, vendor, name,
        representation=representation, version=version,
        compatibility=compatibility, subsystem=subsystem, library=library,
    )


@mcp.tool()
@_documents_root
def meta_new_object(
    directory: str,
    kind: str,
    name: str,
    scope: str | None = None,
    environment: str | None = None,
    access: str | None = None,
    routes: str | None = None,
    report_spec: dict | None = None,
    presentation: str | None = None,
    base: str | None = None,
    root: str | None = None,
    object_presentation: str | None = None,
    record_presentation: str | None = None,
    periodicity: str | None = None,
) -> dict:
    """Create a configuration object: <Имя>.yaml (+ <Имя>.xbsl for kinds with a module).

    directory - the subsystem folder; kind - one of
    meta_project_info(reference=True).creatable_kinds
    (Справочник, Документ, Перечисление, ОбщийМодуль, HttpСервис, Отчет, КлючДоступа,
    ПланОбмена, НаборКонстант, ВиртуальнаяТаблица, Обработка, ЗапланированноеЗадание,
    контракты, права, команды ...). Kinds whose module has a mandatory handler get it
    stubbed; ВиртуальнаяТаблица gets a paired empty .xbql (its query is mandatory).
    Anything the platform will not infer is reported in notes.
    scope overrides visibility; environment selects the context of common modules/structures;
    access sets access control (authenticated users, etc.); routes configures HTTP services
    routes like "GET /, POST /, GET /{id}" (handlers are stubbed in the module);
    report_spec - for Report: {source, rows: [...], columns: [...], measures: [{expr, title}], title};
    presentation - the caption of the element, written where the kind keeps it: the top-level
    Presentation of a report or a command; for a catalog, a document, an exchange plan, an
    integrable application and a settings storage - whose top-level Presentation is the NAME
    of a string attribute, a caption there fails to compile - the list caption
    `Interface.List.Presentation` (the notes name the object caption beside it), as for a
    register, which has no top-level one; `Interface.Record.Presentation` of a constants set
    (its top-level Presentation names a constant), the list caption of a periodic one;
    `Interface.Presentation` of a processing.
    Pass it: without one the very first lint of the new file answers naming/presentation.
    object_presentation - the object caption in the singular, `Interface.Object.Presentation`,
    of a kind with the pair of interface captions (a catalog, a document, an exchange plan, a
    settings storage), where presentation is the list caption in the plural; any other kind
    refuses it. The tool cannot derive the singular from the plural, and naming/presentation
    asks such a kind for both: given both, the new object lints clean.
    record_presentation - the record caption in the singular, `Interface.Record.Presentation`,
    of an information register or a periodic constants set, beside the list caption
    presentation writes; any other kind refuses it (a constants set that is not periodic takes
    its record caption as presentation).
    periodicity - a constants set only: Day, Month, Quarter or Year, in either language
    (NonPeriodic writes the default). A periodic set has a list beside its record, so
    presentation becomes the list caption in the plural and record_presentation the record
    one in the singular; given both, the new set lints clean.
    base - for an InterfaceComponent, what the component inherits: "Form" (the default, with
    the form-template wrapper), "Group", "StandardCard", "CustomComponent", a generic like
    "ListForm<Undefined>" - a group is the most common base in a real project, and the default
    scaffold used to be rewritten by hand for it. Either spelling is accepted and the yaml
    gets the one the project writes its types in (a Russian project gets `Тип: Группа`);
    pass the brackets as they are - escaped ones (`&lt;`) are undone, anything else that is
    not a type expression is refused rather than written into the file.

    See also: meta_add_field for the object's own items, meta_add_form for its forms,
    meta_add_route for the routes of an HttpService created without them.
    """
    root_dir = _base(root)
    return _meta(
        root_dir, scaffold.op_new_object,
        _under(root_dir, directory), kind, name,
        scope=scope, environment=environment, access=access,
        routes=routes, report=report_spec, presentation=presentation, base=base,
        object_presentation=object_presentation, record_presentation=record_presentation,
        periodicity=periodicity,
    )


@mcp.tool()
@_documents_root
def meta_add_field(
    yaml_path: str,
    field_kind: str,
    name: str = "",
    type: str | None = None,
    tabular: str | None = None,
    props: dict[str, Any] | None = None,
    root: str | None = None,
    names: list[str] | None = None,
    doc: str | None = None,
) -> dict:
    """Add a section item to an object, the field_kind naming which one:
    "реквизит", "измерение", "ресурс", "значение" (enum), "параметр", "поле" (structure),
    "константа", "свойство" (a contract, an event-log event or an InterfaceComponent - the
    component's `Properties`: a name and a type, no Id; props take DefaultValue, StoredData
    and Contextual), "событие" (an InterfaceComponent's `Events`: a name and the type of the
    event object, "СобытиеКомпонента" when omitted), "табличная-часть", "операция"
    (Processing: also writes the @Handler method into the module), "индекс" (Name + Fields
    with a stub field to replace), "параметр-запроса" (Report) or "строка" / "шаблон"
    (LocalizedStrings: key-value mapping sections, `type` carries the VALUE, defaulting to
    the key itself; the key is echoed into the translations the element already has, with the
    DEFAULT-language text - the text of a translation is written by meta_set_localization,
    which takes the values by language, and a call aimed at a translation file itself is
    refused naming it).
    Every kind has an English name too, for a project written in English: attribute, dimension,
    resource, value, parameter, field, constant, property, event, tabular-part, operation,
    index, query-parameter, string, template (case and hyphens do not matter).
    UUIDs, anchoring and indentation are handled here; duplicates and sections invalid for
    the object's kind are rejected. The item joins the end of the section of its kind; a
    section the file lacks is created at the end of the file (a component's `Properties` in
    front of its `Events` when it has them, its `Events` right after its `Properties` - the
    designer's order), and for a register
    `notes` say so - naming, when the sibling data section already exists (`Resources` while
    a "реквизит" is asked, and the other way round), the field_kind that would have placed
    the item beside the existing fields.

    doc - the item's description, written as its documentation comment: the `##` lines at the
    head of the item, after its `-` and before the first key - the place the development
    environment reads the comment from and keeps it when it writes the file. A multi-line text
    becomes several lines. Refused for an item that holds no such comment (a built-in
    attribute, a "строка" / "шаблон" mapping entry) and for a batch of several `names`.

    type - the item's type, "Строка" when omitted ("СобытиеКомпонента" for a "событие"),
    written in the language of the file either way. A BUILT-IN attribute is added by its
    name ("Номер" / "Дата" of a document, "Код" / "Наименование" / "Владелец" of a catalog)
    and is judged by its own metamodel class - the one metadata_schema answers with for that
    name: no "Ид", a "Тип" only where the class declares one ("Наименование" has none), the
    class default when omitted ("Номер" - "Строка", "Дата" - "ДатаВремя"), a closed set
    enforced ("Номер" takes "Строка" or "Число"), and "Владелец" needs the owner's reference
    type explicitly.

    tabular - target tabular-section name when adding an attribute into it.

    names - several items of this kind in one call, with the same type, props and tabular:
    the values of an enumeration, a row of attributes. Composes with `name`, which goes
    first. The batch is planned whole before anything is written, so a taken or repeated
    name refuses all of it and the file stays as it was. The kinds `операция` (it also writes
    the module), `строка` and `шаблон` (they echo into the translations) take one call each;
    many strings at once are meta_set_localization with entries.

    props - the item's other properties as {"Property": value}: DefaultValue, Presentation,
    MaxLength and whatever else the item's class declares (ask metadata_schema with
    sections=["<section>"] and names=["<name>"] for the list - a built-in "Номер" declares
    "Длина", "Уникальность" and "Автонумерация" where a regular attribute does not). Names
    are checked against that class in either language; Name/Type/Id belong to the parameters
    above, not here. A scalar is written as a yaml scalar (quoted where a bare one would be
    ambiguous); a boolean in the words of the file's language - `True`/`False` in an English
    file, their Russian pair in a Russian one. A nested block is a dict - {"Автонумерация": {"Префикс": "ЗА", "Формат":
    {"ДлинаПрефикса": 2}}} - or dotted keys ({"Автонумерация.Префикс": "ЗА"}), checked the
    same way level by level; a list property ("СерииНумерации") is a list of scalars. A
    block the metamodel describes as opaque ("Представление") is refused with its class
    named - it still goes into the yaml by hand.

    See also: meta_set_field_property for an item that already exists,
    meta_set_localization for the TEXTS of a localized-string key (this tool writes the
    key and the default-language text, every translation is written there),
    meta_add_localization for a language the element does not have yet.
    """
    base = _base(root)
    if names:
        batch = ([name] if name else []) + list(names)
        return _meta(
            base, scaffold.op_add_fields, _under(base, yaml_path), field_kind, batch,
            type_=type, tabular=tabular, props=props, doc=doc,
        )
    if not name:
        return _failed(scaffold.ScaffoldError(
            "Нужно имя: name для одного элемента или names для нескольких"), base)
    return _meta(
        base, scaffold.op_add_field, _under(base, yaml_path), field_kind, name, type_=type,
        tabular=tabular, props=props, doc=doc,
    )


@mcp.tool()
@_documents_root
def meta_set_field_property(
    yaml_path: str,
    field_kind: str,
    name: str,
    props: dict[str, Any],
    tabular: str | None = None,
    root: str | None = None,
) -> dict:
    """Set properties on a section item that already exists (a constant, an attribute, a
    dimension, an enumeration value...): an existing property is replaced in place, a new
    one is appended to the item. field_kind takes the words of meta_add_field, Russian or
    English.

    The metadata counterpart of meta_set_component_property, which serves interface
    components only. Names are checked against the item's metamodel class - a built-in
    "Номер" or "Код" by its own class, as in meta_add_field (both languages accepted, written
    in the project's own); Name is refused - renaming is meta_rename_object, which updates the
    references too. Values take the shapes meta_add_field takes: a nested block as a dict or
    dotted keys replaces whatever stands under that key whole; a scalar over an existing
    block is refused rather than flattened into it. A "Тип" is read like the `type` of
    meta_add_field: markup escapes (`&lt;`, `&gt;`) undone, platform names written in the
    language of the file, a built-in item held to the types its class allows.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_set_field_property,
        _under(base, yaml_path), field_kind, name, props, tabular=tabular,
    )


@mcp.tool()
@_documents_root
def meta_add_route(yaml_path: str, routes: str = "", template: str = "", methods: str = "",
                   root: str | None = None) -> dict:
    """Add routes to an existing HttpСервис: url templates in the yaml plus handler stubs
    in the module. Existing routes are skipped (reported in notes); handler names never
    collide with the ones already declared.

    Two ways to say the same thing: `routes` as text ("GET /orders, POST /orders"), or a
    single `template` with its `methods` (comma separated) - the second is what "add a
    method to this template" looks like, and an EXISTING template is extended with the
    missing verbs only. The verbs: GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS.

    See also: meta_new_object takes the routes of a service at creation time;
    meta_add_method adds a method no route calls.
    """
    base = _base(root)
    if not routes:
        try:
            routes = scaffold.routes_for(template, [m for m in methods.split(",")])
        except scaffold.ScaffoldError as exc:
            return {"ok": False, **_failed(exc, base)}
    return _meta(base, scaffold.op_add_route, _under(base, yaml_path), routes)


@mcp.tool()
@_documents_root
def meta_add_localization(yaml_path: str, language: str, root: str | None = None) -> dict:
    """Add a translation file (the Localization section) to a LocalizedStrings element:
    Localization/<Code>/<Name>.yaml next to the element. The file repeats the
    Strings/Templates sections with the default-language values for the translator to
    replace in place.

    language - the name of the language in either project spelling (Vietnamese) or its
    folder code (Vi). The languages, and the compatibility mode each one needs, come from the
    platform data. The language must be declared in LocalizationLanguages of the project
    descriptor, must differ from DefaultLanguage, and must be allowed by the project's
    CompatibilityMode. Candidates come from meta_localization_info.

    See also: meta_set_localization writes the TEXT of one string into every language at
    once - this tool only adds the language and echoes the keys into it.
    """
    base = _base(root)
    return _meta(base, scaffold.op_add_localization, _under(base, yaml_path), language)


@mcp.tool()
@_documents_root
def meta_set_localization(
    yaml_path: str,
    name: str = "",
    values: dict[str, str] | None = None,
    entries: dict[str, dict[str, str]] | None = None,
    section: str = "",
    dry_run: bool = False,
    full_text: bool = False,
    root: str | None = None,
) -> dict:
    """Write localized strings into every language at once - the element and its translations.

    meta_add_localization adds a LANGUAGE; a row had nothing, so a caption was typed into the
    element and again into its English twin, and the two files drifted apart with nothing but
    a pair of eyes to compare them.

    yaml_path - the LocalizedStrings element (the translations sit under Localization/<Code>);
    name, values - ONE key: the key (one word) and {language: text}. A language is named any
                way it reasonably holds it - its name in either project spelling, or the
                folder code (Ru, En, Vi).
    entries   - MANY keys in one call instead: {key: values}, values shaped like the ones
                above. Composes with name/values (one extra key on top of the batch); a key
                named by both is refused rather than letting one silently win. Every file
                touched by more than one key is still read once and written once - a batch
                of sixty keys used to mean sixty independent reads and writes of the SAME
                pair of files, each discarding the row the one before it had just added.
    For either form: the default language's text goes into the ELEMENT (that is where the
    platform keeps it), every other one into its own translation file. A language named here
    without a translation file is refused, naming meta_add_localization; an existing language
    a key says nothing about still gets the row, with the default text and a note, so no
    translation is left a key short.
    section   - Rows or Templates, in either spelling; left out, a key keeps the section it
                already lives in and a new one goes to Rows.
    dry_run   - report without writing: `summary`, one entry per file per key - key,
                language, file, the text before and after. A single key used to mean
                printing the WHOLE of every touched file to show a one-line change (over
                100 KB for one key on a two-language project); the summary is what changed,
                nothing else. full_text=True asks for the files back too, the way a plain
                dry-run answers elsewhere in this toolkit - `files`, next to `summary`.
    A batch is either fully planned or not applied at all: the first invalid key (an unknown
    language, a name that would not survive being written bare, a key without a translation
    file) is refused before anything is computed for the files after it, so a caller who
    only ever applies what this tool returns cannot end up with half a batch on disk.

    See also: meta_add_field adds the KEY itself (with the default-language text),
    meta_add_localization adds a language, meta_localization_info says which languages
    and translations the element already has.
    """
    base = _base(root)
    merged = dict(entries or {})
    if name:
        if name in merged:
            return _failed(scaffold.ScaffoldError(
                f"Ключ {name} назван и в name, и в entries"), base)
        merged[name] = dict(values or {})
    if not merged:
        return _failed(scaffold.ScaffoldError(
            "Нужен ключ: name+values для одной строки или entries для нескольких"), base)
    try:
        outcome = scaffold.op_set_localization_batch(
            _under(base, yaml_path), merged, section=section,
        )
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    summary = [
        {"key": e.key, "language": e.language, "file": str(e.file), "old": e.old, "new": e.new}
        for e in outcome.entries
    ]
    if dry_run:
        payload = {
            "root": str(base), "file": str(_under(base, yaml_path)),
            "summary": summary, "notes": outcome.result.notes, "dry-run": True,
        }
        if full_text:
            payload["files"] = outcome.result.as_dict()["files"]
        return payload
    out = _apply_and_lint(outcome.result, base)
    out["summary"] = summary
    return out


@mcp.tool()
@_documents_root
def meta_localization_info(yaml_path: str, root: str | None = None) -> dict:
    """The localization picture of a LocalizedStrings element: the declared languages, the
    default one, the translations already present and the candidate languages a translation
    can be added for (folder codes - Ru, En, Vi - with their Russian names in `names` and their
    English ones in `names_en`). `file` names the absolute path read.

    The languages come from the platform data, each with the compatibility mode it needs: a
    language a newer mode added is no candidate for a project of an older one, and `notes`
    say why, as they name a listed value the data knows no language by.

    See also: meta_add_localization adds one of the candidate languages,
    meta_set_localization writes the text of a string into every language at once.
    """
    base = _base(root)
    path = _under(base, yaml_path)
    try:
        info = scaffold.localization_info(path)
    except (scaffold.ScaffoldError, OSError) as exc:
        return _failed(exc, base)
    return {"root": str(base), "file": str(path), **info}


@mcp.tool()
@_documents_root
def meta_add_method(
    module_path: str,
    name: str,
    params: str = "",
    returns: str = "",
    annotations: str = "",
    after: str = "",
    before: str = "",
    body: str = "",
    root: str | None = None,
) -> dict:
    """Insert a method into an existing .xbsl module without tearing annotation blocks apart.

    Use this instead of editing the module by a text anchor: an anchor like "метод Имя" lands
    between an annotation block and the method it belongs to, so the new method inherits the
    neighbour's @НаСервере/@Локально while the neighbour loses them - valid syntax the linter
    cannot see, which surfaces only as unrelated compiler errors on deploy. The insertion
    point here is always a method border, annotations included.

    Placement: `after` or `before` name an existing method (mutually exclusive), otherwise the
    method is appended. `annotations` is a whitespace-separated list, `@` optional; `body` is a
    single line put in place of the `// TODO` stub.

    See also: meta_add_handler for a method that answers an EVENT of a component - it
    writes the binding in the yaml and the stub with the event's own parameters.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_add_method, _under(base, module_path), name,
        params=params, returns=returns or None, annotations=annotations or None,
        after=after or None, before=before or None, body=body or None,
    )


@mcp.tool()
def meta_add_form(
    root: str,
    name: str | None = None,
    yaml_path: str | None = None,
    forms: list[str] | None = None,
    overwrite: bool = False,
    card_min_width: int | None = None,
    card_placeholder: str | None = None,
) -> dict:
    """Generate interface forms for an object and register them in its Интерфейс section.

    root - the caller's project or repository root (absolute): the object is searched under
    it by name, a relative yaml_path resolves against it, and the answer names it as `root`
    next to the absolute paths written.
    forms - subset of ["object", "list", "list-cards", "record", "report", "processing"];
    default: object+list for data objects, report for Report, processing for Processing.
    "record" is the information register's record form (`RecordForm<Register.Record>`, the
    fields bound to `Record`): a register has no object form, and its record is the editable
    thing. The generated
    forms carry real content: input fields per attribute, dynamic-list columns,
    tabular-section tables, hierarchy support; the processing form wires the operation
    commands (MainCommand/UsualCommands from the Commands type).

    "list-cards" builds the list form as a card grid (ПроизвольныйСписок with a matrix
    КонтейнерСтрок) instead of a table, and adds the row component СтрокаСписка<Имя>: the
    card shows a title, a photo (ДвоичныйОбъект.Ссылка attribute) and up to three more
    fields - notes report what landed on the card and what did not. It replaces "list"
    (same form file), so passing both is an error. card_min_width - grid column width
    (default 400, 250 with a photo); card_placeholder - image expression used when the photo
    is empty, e.g. "Ресурс{Аккаунт.svg}.Ссылка".

    Captions go through the project's dictionary: when the subsystem folder holds ONE
    LocalizedStrings element and the project declares two localization languages, the form's
    caption and every column caption are written as `$Dictionary.Name` and the keys the
    references need are added to that dictionary (and echoed into the translations it already
    has) in the same operation - a reference to a key nobody declares fails the apply. Without
    such a dictionary the captions stay literals, as before.

    Existing form files are skipped unless overwrite=true.

    See also: meta_component_tree reads the generated form for editing, meta_add_handler
    binds an event of a node to a method of the paired module.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_add_form,
        base, name=name,
        yaml_path=_under(base, yaml_path),
        forms=forms, overwrite=overwrite,
        card_min_width=card_min_width, card_placeholder=card_placeholder,
    )


@mcp.tool()
def meta_add_dependency(
    root: str,
    vendor: str,
    name: str,
    version: str,
    project_yaml: str | None = None,
) -> dict:
    """Attach a library to the project descriptor's Libraries section.

    root - the caller's project or repository root (absolute): the project descriptor is
    searched under it, a relative project_yaml resolves against it, and the answer names it
    as `root` next to the absolute path written.
    version is the library's RELEASE version (digits and dots, e.g. "2.0"), not a build
    version ("1.0-42"): a release is issued in the control panel and that step has no API.
    Different versions of one library within a project are not allowed, so attaching an
    already attached library updates its version in place.

    The library's vendor/name/version and the qualified names of the types it exports come
    from parsing its archive: `elemctl inspect <file.xlib>`. Currently attached libraries
    are listed by meta_project_info (projects[].libraries).

    After attaching, types with ОбластьВидимости: Глобально are addressed as
    vendor::name::Подсистема[::Пакет]::ИмяТипа; the qualified subsystem name goes into
    Использование of a subsystem and into импорт.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_add_dependency,
        base, vendor, name, version,
        project_yaml=_under(base, project_yaml),
    )


@mcp.tool()
def meta_set_access(
    root: str,
    name: str | None = None,
    yaml_path: str | None = None,
    default: str | None = None,
    permissions: dict | None = None,
    calc_by: list[str] | None = None,
) -> dict:
    """Set КонтрольДоступа.Разрешения on an object (a precise yaml edit, kind-aware).

    root - the caller's project or repository root (absolute): the object is searched under
    it by name, a relative yaml_path resolves against it, and the answer names it as `root`
    next to the absolute path written.
    default - the method for the default right (the common case); permissions - methods
    for individual rights, e.g. {"Чтение": "РазрешеноВсем"} (custom rights of a ПравоНаЭлемент
    are written as "ПравоНаX.ИмяПрава"). Methods: РазрешеноВсем, РазрешеноАутентифицированным,
    РазрешеноАдминистраторам, РазрешенияВычисляются, РазрешенияВычисляютсяДляКаждогоОбъекта.
    Rights and methods are taken in English as well, the way an English yaml spells them -
    {"Read": "PermitEveryone"}, default="PermitAuthenticated" - and written in the language of
    the file either way.
    calc_by sets the calculation basis - mandatory when permissions are calculated per object
    (per-object/RLS rights).

    Rights per kind and the current state come from meta_object_info (access / access_rights)
    and meta_project_info (access_default per object; no section means the platform applies
    РазрешеноАдминистраторам). The computed-permission handlers are business logic and are NOT
    written here - notes remind which ones the object then needs.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_set_access,
        base, name=name,
        yaml_path=_under(base, yaml_path),
        default=default,
        permissions={str(k): str(v) for k, v in permissions.items()} if permissions else None,
        calc_by=calc_by,
    )


@mcp.tool()
def meta_rename_object(
    root: str,
    old_name: str,
    new_name: str,
    new_presentation: str | None = None,
    old_presentation: str | None = None,
    yaml_path: str | None = None,
    dry_run: bool = False,
    full: bool = False,
) -> dict:
    """Rename a configuration object and update every reference across the sources.

    root - the caller's project or repository root (absolute): the references are rewritten
    under it, a relative yaml_path resolves against it, and the answer names it as `root`
    next to absolute paths.
    Renames the object's files (yaml, modules, its forms `<Имя>Форма*`, the card-list row
    component `СтрокаСписка<Имя>`, the WSDL descriptions `<Имя>.Wsdl.<N>.wsdl` of a SOAP
    service client with their numbers, and its imported `.xsd` schemas) and rewrites references: yaml type/table/form keys,
    `=` bindings, .xbsl code (string literals are left intact) and composite form names.
    Comments of modules and yaml get the new name whole. A translation dictionary is not
    rewritten as a source: the translation of each comment line the rename changed is carried
    to the new key, the old key stays, and `tokens` pairs of the old name are named in the
    notes - the English spelling of the new name is the author's call.
    Attributes, components or dynamic-list fields that merely share the old name are NOT
    touched. new_presentation/old_presentation update Заголовок/Представление values of the
    object and its forms (defaults: the new name). yaml_path resolves ambiguity when several
    objects share old_name. dry_run=true returns the plan without writing anything.

    The answer is short: `renames` (the file pairs), `notes` (the first one counts the renamed
    files, the edited files and the replacements), `outside_projects` when the rename edited
    files no project owns - a translation dictionary beside the project - and the lint of
    the written files. full=True lists every edited file as well: `files`, and one line per
    file in `notes`.

    See also: meta_delete_object removes the same set of files instead of renaming it;
    meta_move_object carries it into another folder under the same name.
    """
    base = _base(root)
    try:
        result = scaffold.op_rename_object(
            base, old_name, new_name,
            new_presentation=new_presentation, old_presentation=old_presentation,
            yaml_path=_under(base, yaml_path),
        )
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        plan = _absolute(result.as_dict(content=False), base)
        return plan if full else _short_rename(result, base, {**plan, "dry-run": True})
    out = _apply_and_lint(result, base)
    return out if full else _short_rename(result, base, out)


def _short_rename(result: scaffold.ScaffoldResult, base: Path, answer: dict) -> dict:
    """A rename answer without the file-by-file lists: sixty edited files cost two of them."""
    short = {key: answer[key] for key in ("root", "dry-run", "renames") if key in answer}
    short["notes"] = list(result.notes)
    outside = scaffold.outside_projects([change.path for change in result.changes], base)
    if outside:
        short["outside_projects"] = [str(_under(base, path)) for path in outside]
    if "lint" in answer:
        short["lint"] = answer["lint"]
    return short


@mcp.tool()
def meta_delete_object(
    root: str,
    name: str | None = None,
    yaml_path: str | None = None,
    dry_run: bool = True,
) -> dict:
    """Delete a configuration object whole: the yaml/module pair, its forms `<Имя>Форма*`
    and the card-list row component `СтрокаСписка<Имя>`, with their pairs, and the WSDL
    descriptions `<Имя>.Wsdl.<N>.wsdl` and imported `.xsd` schemas of a SOAP service client. A subsystem in
    1C:Element is the folder the files live in, so the membership goes away with the files.
    Every REMAINING mention of the name across the project is listed by file and line
    (string literals and comments included - a router string, seeding, dictionary keys)
    and deliberately NOT edited: which mention is dead code is the author's call.
    root - the caller's project or repository root (absolute): the object is searched under
    it, a relative yaml_path resolves against it, and the answer names it as `root` next to
    absolute paths. yaml_path resolves ambiguity between namesakes. Deletion is irreversible,
    so dry_run defaults to TRUE - the first call returns the plan; repeat with
    dry_run=false to perform it.

    See also: meta_rename_object when the object stays and only its name changes - it
    rewrites the references instead of listing them.
    """
    base = _base(root)
    try:
        result = scaffold.op_delete_object(
            base, name, yaml_path=_under(base, yaml_path),
        )
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        payload = _absolute(result.as_dict(content=False), base)
        payload["dry-run"] = True
        return payload
    scaffold.apply_result(result)
    return _absolute(result.as_dict(content=False), base)


@mcp.tool()
def meta_move_object(
    root: str,
    yaml_path: str,
    target_dir: str,
    dry_run: bool = False,
) -> dict:
    """Move a configuration object into another folder of its project and keep it reachable.

    target_dir - a package of the object's subsystem (a folder that does not exist yet becomes a
    new package), another package, the subsystem root or a folder of another subsystem. The
    object moves with its forms `<Имя>Форма*`, modules, list row and list table (and the
    translations of a localized-strings element, the WSDL descriptions of a SOAP service
    client, including its imported `.xsd` schemas).
    An element of a package lives in the package's own namespace: another subsystem reaches it
    only through `импорт Subsystem::Package`, while the root and the packages of one subsystem
    see each other. So the move adds that import where a reference now needs it - modules and
    yaml `Import` sections of other subsystems, the moved files themselves when the move
    crosses a subsystem boundary, the project module, the yaml of a virtual table whose query
    names a moved table - rewrites qualified names that spell the old place (the full
    `Vendor::Project::Subsystem::Form.ListRowData` type of a generated form included) and adds
    the subsystem to `Using` where a new cross-subsystem import needs it. The decision
    is made by the linter's own import rules run before and after the move. Refused: a target
    outside the project's subsystems, a taken name, and a non-public element left reachable
    from another subsystem. An import the move made unnecessary is named in notes, not removed.
    root - the caller's project or repository root (absolute): references are looked for under
    it, relative paths resolve against it, and the answer names it as `root`. dry_run=true
    returns the plan (renames, files, notes) without writing.

    See also: meta_rename_package renames a package folder, meta_rename_object renames the
    object itself, meta_project_info lists the packages.
    """
    base = _base(root)
    try:
        result = scaffold.op_move_object(
            base, _under(base, yaml_path), _under(base, target_dir),
        )
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        return _absolute(result.as_dict(content=False), base)
    return _apply_and_lint(result, base)


@mcp.tool()
def meta_rename_package(
    root: str,
    package_dir: str,
    new_name: str,
    dry_run: bool = False,
) -> dict:
    """Rename a package of a subsystem: its folder and every name that spells it.

    package_dir - the package folder inside a subsystem folder (a nested package works too);
    new_name - an identifier. Every file under the folder moves (nested packages, resources,
    translations), and the sources under root get `импорт Subsystem::Old[::Nested]`, the
    `Import` items and the qualified names `Subsystem::Old::Element` (with the project's
    `Vendor::Project::` prefix or without) rewritten to the new name. A file of another project
    under root is edited only where it spells the full name with this project's prefix. Short
    names need nothing. Notes remind of the translation dictionary pair a new Cyrillic name
    needs when the project has a dictionary.
    root - the caller's project or repository root (absolute); relative paths resolve against
    it, and the answer names it as `root`. dry_run=true returns the plan without writing.

    See also: meta_move_object moves an object into a package, meta_project_info lists the
    packages.
    """
    base = _base(root)
    try:
        result = scaffold.op_rename_package(base, _under(base, package_dir), new_name)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        return _absolute(result.as_dict(content=False), base)
    return _apply_and_lint(result, base)


@mcp.tool()
def meta_move_resource(
    root: str,
    resource_path: str,
    target_dir: str,
    dry_run: bool = False,
) -> dict:
    """Move a resource file - or a folder of them - into another folder of its `Resources` folder.

    resource_path - a file or a folder inside the `Resources` folder of a subsystem or a package;
    target_dir - that `Resources` folder itself or a folder in it (a folder that does not exist
    yet is created: the platform keeps no empty folder, so a folder starts with its first file).
    A resource is addressed by its path under the folder, so the move rewrites the static
    references that resolve to the moved files: `Resource{Old/file.svg}` literals of modules and
    yaml bindings and the bare values of image properties, with a namespace
    (`Subsystem::Old/file.svg`) or without one - a bare key from the subsystem itself or from a
    file importing it. A key two visible folders hold is named in notes rather than rewritten.
    String literals that spell the old path (`ResourcesPackage.Current().Get("Old/...")`) are
    resolved at run time and are listed in notes by file and line, never edited. Refused: a
    target in the `Resources` folder of another subsystem or package (the file would change its
    namespace, and a lookup by a string in the old place has nothing to rewrite), a taken name,
    the resources description `Resources.yaml`.
    root - the caller's project or repository root (absolute): references are looked for under
    it, relative paths resolve against it, and the answer names it as `root`. dry_run=true
    returns the plan (renames, files, notes) without writing.

    See also: meta_rename_resource_folder renames a folder, meta_delete_resource_folder removes
    one, meta_move_object moves a configuration object.
    """
    base = _base(root)
    try:
        result = scaffold.op_move_resource(
            base, _under(base, resource_path), _under(base, target_dir),
        )
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        return _absolute(result.as_dict(content=False), base)
    return _apply_and_lint(result, base)


@mcp.tool()
def meta_rename_resource_folder(
    root: str,
    folder_dir: str,
    new_name: str,
    dry_run: bool = False,
) -> dict:
    """Rename a folder inside a `Resources` folder: every file under it and every key naming one.

    folder_dir - a folder inside the `Resources` folder of a subsystem or a package (the
    `Resources` folder itself is refused); new_name - the new folder name, a segment of the keys.
    The files move under the new name, the static references that resolve to them are
    rewritten (the same reading as meta_move_resource), and the string literals that spell the
    old path are listed in notes by file and line - a lookup by a computed string is left to
    the author. Notes remind of the translation dictionary pair a new Cyrillic name needs when
    the project has a dictionary.
    root - the caller's project or repository root (absolute); relative paths resolve against
    it, and the answer names it as `root`. dry_run=true returns the plan without writing.

    See also: meta_move_resource moves a resource into a folder, meta_delete_resource_folder
    removes a folder, meta_rename_package renames a package.
    """
    base = _base(root)
    try:
        result = scaffold.op_rename_resource_folder(base, _under(base, folder_dir), new_name)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        return _absolute(result.as_dict(content=False), base)
    return _apply_and_lint(result, base)


@mcp.tool()
def meta_resource_references(root: str, resource_path: str, limit: int = 100) -> dict:
    """Find every place in the sources that names a resource file or a folder of them.

    resource_path - a file or a folder inside the `Resources` folder of a subsystem or a
    package. The reading is the one meta_move_resource makes, so the answer lists what a move
    would rewrite or name. Each place has `path`, a zero-based LSP `range` (characters counted
    in UTF-16 code units), the `text` of its line and a `kind`:
    `reference` - a `Resource{...}` literal of a module or a yaml binding, or the bare value of
    an image property, that resolves to the file, with a namespace or without one;
    `ambiguous` - a key that two resources folders visible from the file hold, this one among
    them; `string` - a string literal that spells the path, read at run time by
    `ResourcesPackage.Current().Get()` or a wrapper of the project; `computed` - a string with
    the folder of the file and a computed name, which may name the file; `stem` - a whole string
    that spells the key of the file without its extension, in a module, a yaml or a JSON file of
    the project's resources: seed data names a picture by its code, and the code adds the
    extension at run time.
    For a folder, every file under it counts. `total` is the number of places; `references`
    holds the first `limit` of them, sorted by file and position, and `hasMore` is true when
    the limit left some out - then the list is not all of them, and a call with `limit` at
    `total` lists the rest.
    root - the caller's project or repository root (absolute): references are looked for under
    it, relative paths resolve against it, and the answer names it as `root`.

    See also: meta_move_resource moves a resource and rewrites its keys,
    meta_delete_resource_folder lists them before a folder is deleted.
    """
    base = _base(root)
    try:
        answer = scaffold.resource_references(base, _under(base, resource_path), limit=limit)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    return {"root": str(base), **answer}


@mcp.tool()
def meta_unused_resources(
    root: str,
    include_protected: bool = False,
    limit: int = 100,
) -> dict:
    """Find unreachable-resource candidates without changing or deleting any file.

    The analysis follows static Resource literals, YAML image values, bounded computed resource
    paths, JSON stems and relative links from reached CSS/HTML/SVG/JS resources. `unused` means
    only that none of those known paths reaches the file; external data, reflection and arbitrary
    generated names remain outside proof, so every result is labelled `confidence: candidate`.
    include_protected - also return `dynamic` and `uncertain` files, kept separate from candidates.
    limit - maximum items returned in each list; summary totals always cover the full analysis and
    `hasMore` says whether any requested list was truncated. The tool is read only.
    root - the project or repository root, absolute; relative paths resolve against it.

    See also: meta_resource_references explains every known place naming one resource.
    """
    base = _base(root)
    return resource_usage.compact(
        resource_usage.analyze(base),
        include_protected=include_protected,
        limit=limit,
    )


@mcp.tool()
def meta_delete_resource_folder(
    root: str,
    folder_dir: str,
    dry_run: bool = True,
) -> dict:
    """Delete a folder inside a `Resources` folder with every file under it.

    Nothing is rewritten: the static references that resolve to the deleted files
    (`Resource{...}` literals, bare values of image properties) and the string literals that spell
    the folder's path are listed in notes by file and line - which one is dead code is the
    author's call. The folder goes away with its last file. Deletion is irreversible, so
    dry_run defaults to TRUE - the first call returns the plan; repeat with dry_run=false to
    perform it.
    root - the caller's project or repository root (absolute); relative paths resolve against
    it, and the answer names it as `root`.

    See also: meta_rename_resource_folder when the folder stays under another name,
    meta_delete_object removes a configuration object.
    """
    base = _base(root)
    try:
        result = scaffold.op_delete_resource_folder(base, _under(base, folder_dir))
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if dry_run:
        payload = _absolute(result.as_dict(content=False), base)
        payload["dry-run"] = True
        return payload
    scaffold.apply_result(result)
    return _absolute(result.as_dict(content=False), base)


@mcp.tool()
@_documents_root
def meta_add_subsystem(
    parent_dir: str,
    name: str,
    representation: str | None = None,
    auto_interface: bool = True,
    uses: list[str] | None = None,
    root: str | None = None,
) -> dict:
    """Create a subsystem: a folder with Подсистема.yaml. uses - names of other subsystems
    for the usage block; representation - the navigation caption.

    See also: meta_new_object creates an object INSIDE such a folder - the folder is what
    its `directory` names; meta_project_info lists the subsystems already there. A subsystem
    is a first-level folder of the project: the finer division is a package, a folder
    created with its first object (meta_new_object) or by meta_move_object.
    """
    base = _base(root)
    return _meta(
        base, scaffold.op_add_subsystem,
        _under(base, parent_dir), name,
        representation=representation, auto_interface=auto_interface, uses=uses,
    )


# --- the form designer (the component model of interface forms) --------------------------
#
# meta_component_tree reads; the editing tools compute precise text edits over the form
# model (xbsl.formmodel / xbsl.formedits), apply them to the file and lint what they
# wrote - the same contract as the writing meta_* tools. Node ids are positional paths
# ("Наследует/Содержимое[0]") and stay valid only until the next edit: re-read the tree
# after every change. Every node argument also takes the `Name` of a component that is
# unique in the form (formmodel.get_node), so a node known by its name needs no tree read
# first. meta_remove_components / meta_move_components are the batch
# spellings: one call, one edit pass over several nodes. The remaining designer
# operations (wrap/unwrap/duplicate/rename) are exposed through the CLI
# (`xbsl form-edit`) and the LSP for now.


def _form_write(base: Path, yaml_path: str, op: str, args: dict) -> dict:
    try:
        outcome = formedits.op_component_edit(_under(base, yaml_path), op, args)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    out = _apply_and_lint(outcome.result, base)
    if outcome.node is not None:
        out["node"] = outcome.node
    return out


@mcp.tool()
@_documents_root
def meta_component_tree(
    yaml_path: str,
    node_id: str = "",
    name: str = "",
    max_depth: int = 0,
    properties: bool = True,
    brief: bool = False,
    root: str | None = None,
) -> dict:
    """The node tree of an interface component (ВидЭлемента: КомпонентИнтерфейса).

    Returns {root, file} - components and slots with ids, types, names, source spans and
    properties (scalars, =/$ bindings, composite values, При*/После*/Перед* handlers).
    Children live in the slots Содержимое / Страницы / Колонки / Команды / КомандыСтроки /
    Шапка / Подвал; other nested values are properties. Use the node ids with
    meta_add_component / meta_move_component / meta_remove_component / the batch
    meta_move_components / meta_remove_components / meta_set_component_property;
    ids are positional, so re-read the tree after any edit. Those tools also take the
    `Name` of a component in place of its id when no other component in the form carries
    it; a repeated name is refused with the paths to choose from. `file` is the absolute
    path of the file read; the base directory is not repeated, since `root` here is the tree.

    componentProperties lists the records of the top-level Свойства section (the
    component's own properties: name, type and their spans) - they are not tree nodes.

    A big form does not fit one answer (a real one reached a quarter of a million
    characters), so the tree can be asked for in parts. All four narrowings compose:

    * node_id - the subtree under that node instead of the whole form (a path, or a
      `Name` unique in the form);
    * name - the subtree of the component with this `Name` (what a person knows; the
      ids are positional). Several matches come back in "roots", not "root";
    * max_depth - how many levels below the root to unfold (0 - no limit, 1 - the
      root and its children); a node whose children were left out carries
      "childrenOmitted";
    * properties=False - names and ids only, each component reporting
      "propertyCount". This is the biggest cut: properties are most of the bytes.
    * brief=True - the SKELETON: id, kind, type, name and slot per node, no spans and
      no property records at all. A few kilobytes for a form whose full tree is
      hundreds; enough to address any node in the editing tools, and the way to find
      the branch worth reading in full. Composes with the other three.

    A whole form whose tree is big carries a "hint" naming these knobs.

    componentProperties comes back with the whole form only - it belongs to the
    element, not to a node.
    """
    base = _base(root)
    path = _under(base, yaml_path)
    try:
        form = formedits.load_form(path)
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    if node_id and name:
        return {"error": "Укажите либо node_id, либо name – это два способа выбрать один узел",
                "file": str(path)}
    depth = None if not max_depth or max_depth < 0 else max_depth
    shape = {"max_depth": depth, "properties": bool(properties)}

    def as_dict(node):
        if brief:
            return formmodel.node_skeleton(node, max_depth=depth)
        return formmodel.node_dict(node, **shape)

    if name:
        found = formmodel.find_by_name(form.root, name)
        if not found:
            return {"error": f"Компонент с именем \"{name}\" в форме не найден", "file": str(path)}
        return {"roots": [as_dict(n) for n in found], "file": str(path)}
    if node_id:
        try:
            node = formmodel.get_node(form, node_id)
        except scaffold.ScaffoldError as exc:
            return {"error": str(exc), "file": str(path)}
        return {"root": as_dict(node), "file": str(path)}
    out = {
        "root": as_dict(form.root),
        "componentProperties": formmodel.component_properties_dicts(form),
        "file": str(path),
    }
    nodes = formmodel.node_count(form.root)
    if not brief and depth is None and nodes > _TREE_HINT_NODES:
        # The whole tree of a real form ran to a quarter of a million characters, and the
        # session that asked for it read all of that to learn the ids of a few groups. The
        # knobs existed; the answer did not say so.
        out["hint"] = (
            f"the tree holds {nodes} nodes: brief=true answers with the skeleton (ids, "
            "kinds, types, names, slots), node_id/name take one branch, max_depth cuts the "
            "descent, properties=false drops the property records"
        )
    return out


#: A whole tree bigger than this carries the hint about the narrowing knobs.
_TREE_HINT_NODES = 60


@mcp.tool()
@_documents_root
def meta_add_component(
    yaml_path: str,
    parent_id: str,
    slot: str,
    type: str | None = None,
    name: str | None = None,
    before: str | None = None,
    after: str | None = None,
    root: str | None = None,
) -> dict:
    """Insert a new component (Тип and/or Имя) into a slot of the parent node.

    parent_id is a path from meta_component_tree or the `Name` of a component unique in
    the form; slot is one of the child-bearing keys
    (Содержимое, Страницы, Колонки, Команды, КомандыСтроки, Шапка, Подвал). By default
    the component lands at the end of the slot; before/after position it against a
    sibling, named the same way. A missing slot is created; a slot holding a single
    nested mapping is converted to the "-" list form. The edit touches only the affected
    lines - formatting and comments elsewhere survive.

    See also: meta_set_component_property sets the properties of the new node,
    meta_add_handler binds its events, meta_insert_fragment pastes a ready subtree.
    """
    return _form_write(_base(root), yaml_path, "insert", {
        "parent": parent_id, "slot": slot, "type": type, "name": name,
        "before": before, "after": after,
    })


@mcp.tool()
@_documents_root
def meta_insert_fragment(
    yaml_path: str,
    parent_id: str,
    slot: str,
    fragment: str,
    before: str | None = None,
    after: str | None = None,
    root: str | None = None,
) -> dict:
    """Paste a ready yaml block of ONE component (a copied subtree) into a slot.

    fragment - the component block as copied from another form: `Тип: ...` plus its
    nested keys, optionally with attached comments above; the component type is NOT
    checked against any catalog (project components are valid). A list, several
    components or a fragment without a top-level Тип are rejected with a clear error.
    The block is re-indented to the destination; slot rules match meta_add_component
    (missing slot created, a single-mapping slot converts to the list form), and so does
    the way parent_id, before and after name nodes: a path or a unique `Name`.
    A `#` comment of the fragment goes where the development environment reads it, the way
    the yaml/plain-comment fix puts it: a comment above the component moves inside the node
    as `##`. A comment with no such place stays as pasted, and `notes` say why: the visual
    editor drops it on the first save. Without the Element data the places are unknown, and
    the comments stay as pasted with a note.
    """
    return _form_write(_base(root), yaml_path, "insert_fragment", {
        "parent": parent_id, "slot": slot, "fragment": fragment,
        "before": before, "after": after,
    })


@mcp.tool()
@_documents_root
def meta_fold_comments(
    paths: list[str],
    dry_run: bool = True,
    take_proposed: bool = False,
    root: str | None = None,
    compact: bool = False,
) -> dict:
    """Fold the yaml comments the development environment does not read into a node description.

    The CLI `xbsl fold-comments`. The environment reads a comment of an element description
    in one place only - a `##` block at the head of a node that has room for a description -
    and the visual editor drops a plain `#` comment on its first save. A comment about a node
    with no room of its own (a property of a component, an item of a list without a
    description, a key of the element) moves into the description of the nearest node that
    has room, as an item naming its subject: `## * \\`Path\\`:` over the lines of the comment,
    which keep their text and so their pairs in a translation dictionary.

    paths - files and folders with element descriptions (.yaml; a folder is walked);
    dry_run - TRUE by default: the answer is the plan and nothing is written. Repeat with
              dry_run=false to write; a file whose result fails the audit is never written;
    take_proposed - apply the proposed moves too (the CLI --all): the ones that may be read two
              ways - the first block of a file above a key outside the head, the heading of a
              section, a block in a localization file, an item of a list without a name, a
              block above a list. Without it they are listed with `action: proposed` and a
              `reason`.
    The answer is the report of `xbsl fold-comments --format json` plus `root` (and `dry-run`
    on a dry run): `files` - a record per file with a block to move, {file (absolute),
    changed, moves: [{line, kind, action (applied|proposed|left), target_line, subject,
    reason, notes}], audit}; `written` - the files written; `summary` - the moves counted as
    `kind/action`. The audit is the check a file passes before it is written: the yaml parses
    to the same data, every line of every comment is still there, the comment rules find
    nothing but the blocks left on purpose, and a second pass has nothing to move. A path
    that does not exist is refused, naming it.
    The report names every move: over a project of three hundred descriptions that have never
    been folded it runs to a quarter of a megabyte. Pass the files you edited, or ask for
    compact - the short report of a whole tree, a few kilobytes:
    compact - `files` gives way to counts and the moves worth a look, the way `compact` of
              `lint_paths` holds findings short. `written` and `summary` stay; `counts` - the
              files with a block, the files the fold changes, the moves by action (applied,
              proposed, left) and the notes; `by_file` - {file: {applied, proposed, left}}, the
              files with the most moves first, up to 10, past that `by_file_hint`; `review` -
              one line per move worth a look ("path:line kind action `subject` -> target_line -
              reason; notes"): the proposed and left moves first, then the applied ones with a
              note; up to 10, past that `review_hint` counts them; `reasons` - the proposed and
              left moves counted by reason; `audit` - every file the audit stopped, whole
              [{file, audit}]: such a file is not written.
    """
    from xbsl import commentfold

    base = _base(root)
    asked = [_under(base, path) for path in paths]
    missing = [str(path) if path is not None else repr(raw)
               for raw, path in zip(paths, asked) if path is None or not path.exists()]
    if missing:
        return {"error": i18n.t("fold.missing-paths", paths=", ".join(missing)), "root": str(base)}
    files = [path for path in discover([str(path) for path in asked])
             if path.suffix.lower() == ".yaml"]
    folds = commentfold.fold_paths(files, take_proposed=take_proposed)
    written = 0 if dry_run else commentfold.write_folds(folds)
    shape = commentfold.compact_report if compact else commentfold.report
    answer = {"root": str(base), **shape(folds, written)}
    if dry_run:
        answer["dry-run"] = True
    return answer


@mcp.tool()
@_documents_root
def meta_move_component(
    yaml_path: str,
    node_id: str,
    new_parent_id: str,
    slot: str,
    before: str | None = None,
    after: str | None = None,
    root: str | None = None,
) -> dict:
    """Move a node into another (or the same) slot; comments above the node travel along.

    Moving into the node's own subtree is rejected. When the node is the last child, the
    emptied slot key is removed together with it; the destination follows the same slot
    rules as meta_add_component (missing slot created, singleton slot converted to a
    list). before/after position the node against a sibling in the destination slot.
    node_id, new_parent_id, before and after each take a path from meta_component_tree
    or the `Name` of a component unique in the form.
    """
    return _form_write(_base(root), yaml_path, "move", {
        "node": node_id, "new_parent": new_parent_id, "slot": slot,
        "before": before, "after": after,
    })


@mcp.tool()
@_documents_root
def meta_remove_component(yaml_path: str, node_id: str, root: str | None = None) -> dict:
    """Remove a node (with its attached comments); the last child of a slot removes the
    slot key line as well. The root node (Наследует) cannot be removed.
    node_id is a path from meta_component_tree or the `Name` of a component unique in
    the form.
    """
    return _form_write(_base(root), yaml_path, "remove", {"node": node_id})


@mcp.tool()
@_documents_root
def meta_remove_components(yaml_path: str, node_ids: list[str],
                           root: str | None = None) -> dict:
    """Remove several nodes in ONE operation (each with its attached comments).

    node_ids come from meta_component_tree, in any order; repeated ids and ids nested
    inside another removed node are skipped silently. A slot losing ALL its children is
    removed whole (the slot key line goes too). The root node (Наследует) cannot be
    removed. One call = one edit pass, instead of re-reading the tree between removals.
    The name of a component unique in the form works in place of its path.
    """
    return _form_write(_base(root), yaml_path, "remove_nodes", {"nodes": node_ids})


@mcp.tool()
@_documents_root
def meta_move_components(
    yaml_path: str,
    node_ids: list[str],
    new_parent_id: str,
    slot: str,
    before: str | None = None,
    after: str | None = None,
    root: str | None = None,
) -> dict:
    """Move several nodes into one slot in ONE operation, keeping their DOCUMENT order.

    The nodes land as consecutive siblings ordered as they stand in the file (the order
    of node_ids does not matter); nodes from different parents are welcome; repeated ids
    and ids nested inside another moved node are skipped silently. A source slot losing
    all its children is removed whole; the destination follows the same slot rules as
    meta_add_component. before/after position the run against a sibling in the
    destination slot and must not name a moved node. The returned node is the FIRST of
    the moved run. node_ids, new_parent_id, before and after take paths or component
    names unique in the form.
    """
    return _form_write(_base(root), yaml_path, "move_nodes", {
        "nodes": node_ids, "new_parent": new_parent_id, "slot": slot,
        "before": before, "after": after,
    })


@mcp.tool()
@_documents_root
def meta_set_component_property(
    yaml_path: str,
    node_id: str,
    key: str,
    value: str | None = None,
    value_yaml: str | None = None,
    root: str | None = None,
) -> dict:
    """Set, replace or remove a property of a component node.

    node_id - a path from meta_component_tree or the `Name` of the component when no other
    component in the form carries it; a repeated name is refused with the paths of its
    carriers, and the answer's `node` reports the path of the node edited.
    value - a scalar or a binding ("=Объект.Поле", "$Строки.Ключ"): quoted automatically
    when yaml requires it. value_yaml - a composite value as a ready yaml fragment, e.g.
    "Тип: АбсолютныйЦвет\\nЗначение: RGB(F4F6F7)"; it becomes a nested block, a fragment of
    ONE entry included ("Тип: НастройкиРедактированияПереключателя" - some composites have
    no properties of their own), while a flow collection on one line ("[Товар]") is written
    inline after the key. Passing NEITHER removes the key (a composite value goes with its whole
    block). Slot keys (Содержимое etc.) are rejected - children are edited with the
    component tools. A new property lands right after Тип.
    """
    if value is None and value_yaml is None:
        return _form_write(_base(root), yaml_path, "reset_property",
                           {"node": node_id, "key": key})
    return _form_write(_base(root), yaml_path, "set_property", {
        "node": node_id, "key": key, "value": value, "value_yaml": value_yaml,
    })


@mcp.tool()
@_documents_root
def meta_add_handler(
    yaml_path: str,
    node_id: str,
    key: str,
    method: str | None = None,
    signature: str | None = None,
    root: str | None = None,
) -> dict:
    """Bind an event property of a component node to a handler method of the paired module.

    node_id is a path from meta_component_tree or the `Name` of a component unique in the
    form.

    Writes BOTH files: the yaml gets `key: Метод` on the node, the module (same stem,
    .xbsl; created when absent) gets a method stub appended - parameters ("Источник",
    "Событие") and their types come from the event signature. method - an explicit
    handler name: when such a method already exists in the module, only the yaml
    changes (binding to an existing handler). Without method the name is
    <Имя|Тип узла><Ключ> uniquified with a number, and a stub is always added.
    signature - the "(Кнопка, СобытиеПриНажатии)->ничто" string (see ui_schema); when
    omitted it is looked up in the local dataset by the node's type, and without the
    dataset the stub is parameterless. Generic type parameters are grounded through the
    node's own Тип (ПолеВвода<Строка> -> СобытиеПриИзменении<Строка>).

    Returns files+notes+lint plus: method - the final name; created - the module file
    was created; methodAdded - a stub was appended; module - the absolute path of the module.
    """
    base = _base(root)
    try:
        outcome = formhandlers.op_add_handler(
            _under(base, yaml_path), node_id, key, method=method, signature=signature,
        )
    except scaffold.ScaffoldError as exc:
        return _failed(exc, base)
    out = _apply_and_lint(outcome.result, base)
    out["method"] = outcome.plan.method
    out["created"] = outcome.plan.created
    out["methodAdded"] = outcome.plan.method_added
    out["module"] = str(_under(base, outcome.module_path))
    return out


# --- translation dictionary -----------------------------------------------------------------
#
# Filling a dictionary of several thousand entries by reading the files is hopeless: they are
# megabytes, and a wrong guess about an existing spelling costs a collision the platform only
# reports at apply time. These four tools answer in pages instead: what is missing (most
# frequent first, with a place to look at and the platform's own spelling as a hint), what the
# dictionary already says about a word, and a way to write entries back without touching yaml
# by hand.
#
# A root with no dictionary is refused, not answered with an empty one: passed the repository
# root instead of the project directory, the tools reported coverage 0.0 and every name of the
# project as a gap - a report that looked like work. The refusal (load_for_tools) spells where
# a dictionary is looked for, and every answer names the absolute `dictionary` it read.


@mcp.tool()
def translate_status(root: str, against: str = "", full: bool = False) -> dict:
    """Coverage of the project's translation dictionary: how much is done and what is left.

    root - the project directory (the one with the project descriptor), next to which - or
    above which - the xbsl-translation dictionary sits; a root without one is refused with
    the places looked at, and the answer names the absolute `dictionary` read.
    against - a git ref (say `origin/master`): the answer then carries `collisions`, the keys
    the working tree's dictionary files and the ref's translate in more than one place -
    differently (`conflicts`, what the load of the merged dictionary would refuse) or the same
    way (`duplicates`) - so a branch sees a collision with the target branch before the merge.
    A place is a file and a line (`places: [{file, line, value}]`), so a key one file declares
    twice is reported too. The same report as `xbsl translate --check-duplicates --against
    REF`, with `against` naming the ref, common `merge_base`, file count and number of
    selected ref entries. One-sided edits and removals do not resurrect the base copy. A dictionary that does not load - a conflict already in the
    working tree - answers with the `error` naming every conflict and, when a ref was given,
    the `collisions` report next to it.
    full - list every duplicate in `collisions`. By default `duplicates` there holds only the
    ones the ref does not have - what this branch brings - and the rest are counted:
    `duplicates_total`, `duplicates_at_ref` and a `duplicates_hint`. A duplicate the target
    branch already carries is the same on every call of a branch (six rows came to some three
    thousand characters a call); the conflicts are listed whole either way.
    Returns the totals only - a cheap health check before deciding what to fill.
    Two units live here, so read the names: `missing_tokens`, `missing_phrases`,
    `literals_translated` and `missing_literals` count DISTINCT entries - what a dictionary line
    would cover - while `translated`, `missing` and `surfaces` count OCCURRENCES, the places the
    pass touched. `literals_translated` and `missing_literals` are the two halves of one number:
    how many different literal texts the plane names and how many it does not.
    `literal_occurrences` is the odd one out and says so: it counts rewritten SPANS, the size
    of the change rather than the size of the dictionary. `missing_visible_literals` is the
    part of `missing_literals` that fails `xbsl translate --strict`: a yaml text the metamodel
    types `Localizable` with no entry - a presentation, the presentation template of an event
    kind - `Description` aside, since the English page would show the text in Russian. Every
    other literal gap fails nothing: a literal of the code or of an `=` expression, a
    description, a text inside a component tree. `duplicates` counts the keys
    translated the same way in two places, two files or twice in one - harmless to the
    lookups, listed by the CLI's `--check-duplicates` for the copy to take out. `drift` counts
    the phrases whose translation names a name otherwise than its pair - the rows
    `translate_drift` lists; like the duplicates, it does not decide whether the tree builds.
    """
    from xbsl.translation import cli as translate_cli

    project, dictionary, error = translate_cli.load_for_tools(root)
    collisions = None
    if against and project.is_dir():
        found = translate_cli.dictionary_path_for(project)
        if found is not None:
            collisions = translate_cli.collisions_report(found, against, compact=not full)
    if error:
        return {"error": error, "collisions": collisions} if collisions else {"error": error}
    from xbsl.translation import project as project_module

    report_obj = project_module.translate_project(project, dictionary, None)
    totals = report_obj.totals()
    answer = {
        "coverage": totals["coverage"],
        "translated": totals["translated"],
        "missing": totals["missing"],
        "missing_tokens": totals["missing_tokens"],
        "missing_phrases": totals["missing_phrases"],
        "literals_translated": totals["literals_translated"],
        "missing_literals": totals["missing_literals"],
        "missing_visible_literals": totals["missing_visible_literals"],
        "literal_occurrences": totals["literal_occurrences"],
        "platform_gaps": totals["platform_gaps"],
        "duplicates": len(dictionary.duplicates),
        "drift": translate_cli.drift_count(dictionary),
        "problems": report_obj.problems[:20],
        "dictionary": str(translate_cli.dictionary_path_for(project)),
    }
    if collisions:
        answer["collisions"] = collisions
    return answer


@mcp.tool()
def translate_gaps(
    root: str,
    kind: str = "any",
    filter: str = "",
    limit: int = 50,
    offset: int = 0,
    compact: bool = False,
) -> dict:
    """What the dictionary does not cover yet, most frequent first.

    root   - the project directory (the one with the project descriptor); a root without a
             dictionary next to or above it is refused with the places looked at, and the
             answer names the absolute `dictionary` read;
    kind   - 'token' (names), 'phrase' (comment lines), 'literal' (string literals) or 'any';
    filter - a substring of the key;
    limit/offset - the page (limit 0 means all, which can be thousands of rows);
    compact - each row is only {key, kind, count}: the shape of a translator's worklist.
    A full page of hundreds of gaps does not fit an answer - places and suggestions are
    the bulk - while the keys alone do; ask for one full row by `filter` when needed.
    A page that does not carry everything says so: `truncated` is true, `remaining` counts
    what is left and `hint` names the ways to it. A dictionary built from a page taken for
    the whole answer is short exactly by what the page dropped.
    Every full row carries the count, up to a few places to look at, and `suggestion` - the
    platform's own spelling where it has one. A suggestion is a HINT, not an answer: a name
    the project declared may need a different word; a literal never carries one, because
    between the quotes stands as often a sentence as a name.
    A phrase row, compact or not, carries `neighbors` when a short line of the same comment
    (two words or fewer, like `нет.`) was translated by a pair of the dictionary: [{key, value}].
    Such a pair is keyed by the line alone and may have been written for another sentence, so
    the new line and its neighbor are to be read together.
    The key of a literal row is the text between the quotes exactly as the source writes it,
    escaping included (an inner quote reads \\"), and that is the spelling to send back to
    translate_set - on both sides of the entry.
    """
    from xbsl.translation import cli as translate_cli
    from xbsl.translation import entries as entries_module

    refusal = entries_module.kind_refusal(kind)
    if refusal:
        return {"error": refusal}
    project, dictionary, error = translate_cli.load_for_tools(root)
    if error:
        return {"error": error}
    needle = (filter or "").casefold()
    rows = [
        gap for gap in entries_module.gaps_of_project(project, dictionary)
        if (kind in ("any", gap.kind)) and (not needle or needle in gap.key.casefold())
    ]
    page, paging = entries_module.page_of(rows, limit, offset, gaps=True)
    out = {**paging, "dictionary": str(translate_cli.dictionary_path_for(project))}
    if compact:
        out["gaps"] = [
            {"key": gap.key, "kind": gap.kind, "count": gap.count,
             **({"neighbors": gap.as_dict()["neighbors"]} if gap.neighbors else {})}
            for gap in page
        ]
        return out
    out["gaps"] = [
        {**gap.as_dict(), "places": [f"{f}:{ln}" for f, ln in gap.places[:3]]}
        for gap in page
    ]
    return out


@mcp.tool()
def translate_entries(
    root: str,
    filter: str = "",
    kind: str = "any",
    limit: int = 10,
    offset: int = 0,
    compact: bool = False,
) -> dict:
    """What the dictionary already says - the way to keep a new entry consistent with it.

    root   - the project directory (a root without a dictionary next to or above it is
             refused with the places looked at);
    filter - a substring of the key OR of the value (look up a root before inventing a word);
    kind   - 'token', 'phrase', 'literal' or 'any';
    limit/offset - the page (limit 0 means all). Ten rows by default: the question this
             answers is how a word is translated already, and ten rows settle it, while
             fifty full rows on a common stem came to ten kilobytes per call;
    compact - each row is only {key, kind, value}: the shape of an answer to "how is this
             term translated". The file, the line and the scope are the bulk of a full
             row, and they matter only when an entry is to be corrected in place - ask for
             full rows then.
    Every full row names the file and line it lives on, so an entry can be corrected in
    place. A page that does not carry everything says so: `truncated`, `remaining` and a
    `hint` naming the next `offset`.
    """
    from xbsl.translation import cli as translate_cli
    from xbsl.translation import entries as entries_module

    refusal = entries_module.kind_refusal(kind)
    if refusal:
        return {"error": refusal}
    project, _dictionary, error = translate_cli.load_for_tools(root)
    if error:
        return {"error": error}
    path = translate_cli.dictionary_path_for(project)
    needle = (filter or "").casefold()
    rows = [
        entry for entry in entries_module.read_entries(path)
        if (kind in ("any", entry.kind))
        and (not needle or needle in entry.key.casefold() or needle in entry.value.casefold())
    ]
    page, paging = entries_module.page_of(rows, limit, offset)
    out = {**paging, "dictionary": str(path)}
    if compact:
        out["entries"] = [{"key": e.key, "kind": e.kind, "value": e.value} for e in page]
    else:
        out["entries"] = [entry.as_dict() for entry in page]
    return out


@mcp.tool()
def translate_unused(
    root: str,
    kind: str = "any",
    filter: str | list[str] = "",
    since: str = "",
    limit: int = 50,
    offset: int = 0,
    prune: bool = False,
    compact: bool | None = None,
    budget_seconds: float = 300,
    all: bool = False,
) -> dict:
    """The opposite of translate_gaps: what the DICTIONARY still says and the project has not.

    Deleting a component leaves its names and its comment lines in the dictionary for good,
    and nothing else reports them: the strict pass judges what is NOT covered, and
    translate_entries shows where a pair is declared, not whether anything uses it. Finding
    them took a throwaway script over the dictionary keys, twice, and both runs were wrong -
    a substring reading called a stale comment line live (the old line is contained in the
    new one whole), and keys written in single quotes were never looked at.

    root   - the project directory (a root without a dictionary next to or above it is
             refused with the places looked at);
    kind   - 'token' (names), 'phrase' (comment lines), 'literal' or 'any';
    filter - a substring of the key OR of the value, or a LIST of them (a row matches any):
             the way to ask about the names of one component that has just been deleted, or
             about the ten lines a comment sweep took out, in one call rather than ten. The
             answer then carries `unmatched` - the substrings no orphan fell under, which
             for a sweep means the dictionary keeps nothing of those lines;
    since  - the orphans of ONE change, which is what a task cleaning up after itself asks:
             the keys that occurred nowhere but in the lines the change REMOVED, and the
             entries the change itself ADDED to the dictionary - a comment line written and
             reworded inside one branch shows neither wording in the diff against the base,
             and its first pair would otherwise stay for good. A branch or a commit is read
             from the fork point with HEAD to the WORKING TREE, so work not committed yet
             counts; a range `A..B` is handed to git as written, which is how a change
             already merged is examined. The `since` block of the answer sizes both sides:
             `files` of the change and `dictionary_files` / `dictionary_added` of the
             dictionary diff;
    all    - search the whole dictionary without a Git revision. Use this for a project-wide
             audit. Without `since` or a nonempty `filter`, `all=true` is required.
             `all` and `since` are mutually exclusive;
    limit/offset - the page (limit 0 means all); a cut page says so in `truncated`;
    prune  - remove all occurrences of the selected keys from the dictionary files.
             Selection follows `since`, `kind` and `filter`. `limit` and `offset` shape the
             listing only. `pruned.keys` counts pairs and `removed` counts occurrences;
    compact - omitted: a preview lists full rows, a successful prune returns only counts.
             False always includes full rows; True shortens preview rows to {key, kind,
             file, line} and omits the list after pruning. `pruned` counts the removed
             occurrences by kind and dictionary file; `counts` still covers all candidates.
             A partial scan lists its candidates and never claims a removal;
    budget_seconds - how long the walk over the sources may take (300 by default). Past it
             the tool answers with what it has read: `partial` is true, `sources` counts the
             files read of the total, and `note` says how to go on (a larger budget, or a
             narrower `filter` / `kind`). A partial list holds candidates, not a verdict -
             an entry used only in a file not read is in it too - so `prune` does nothing
             on such an answer. Before the budget a call over a large project stayed silent
             until the client gave up on it, half an hour later.
    Every answer carries `counts` - the orphans by kind over the WHOLE filtered set, not
    the page - so the size of a cleaning is known before any page is read.

    The reading is textual, and the direction of its error is the point: a name that also
    occurs in prose may be counted as used, which merely leaves an entry in place, but a LIVE
    entry is never called an orphan. Comment lines are read through the translator's own
    payload reading, so the two sides spell a phrase alike. Literals are keyed the way the
    pass keys them too: a yaml file through the walk of the pass itself, which asks about a
    presentation and a presentation template whole, and a module through the lexer, which
    reads a string inside an interpolation of another string whole. A qualified key
    (`<Owner>.<Name>`) is judged by both halves, since the sources spell them apart.
    """
    import time

    from xbsl.translation import cli as translate_cli
    from xbsl.translation import entries as entries_module

    # The clock starts before git is asked: the budget bounds the whole call, and the git
    # calls have a bound of their own (entries.GIT_TIMEOUT).
    deadline = time.monotonic() + max(float(budget_seconds), 0.0)
    refusal = entries_module.kind_refusal(kind)
    if refusal:
        return {"error": refusal}
    since = since.strip()
    wanted = [filter] if isinstance(filter, str) else list(filter or [])
    needles = {text: text.casefold() for text in wanted if text.strip()}
    if since and all:
        return {"error": i18n.t("translate.unused.scope-conflict")}
    if not (since or needles or all):
        return {"error": i18n.t("translate.unused.scope-required")}
    project, dictionary, error = translate_cli.load_for_tools(root)
    if error:
        return {"error": error}
    path = translate_cli.dictionary_path_for(project)
    removed = None
    if since:
        try:
            removed = entries_module.removed_surfaces(project, since, path)
        except ValueError as exc:
            return {"error": str(exc)}
    hit: set[str] = set()
    found = entries_module.orphans_of(project, path, dictionary, removed, deadline=deadline)
    rows = []
    for entry in found.entries:
        if kind not in ("any", entry.kind):
            continue
        if needles:
            key, value = entry.key.casefold(), entry.value.casefold()
            matched = [text for text, needle in needles.items()
                       if needle in key or needle in value]
            if not matched:
                continue
            hit.update(matched)
        rows.append(entry)
    page, paging = entries_module.page_of(rows, limit, offset)
    counts: dict[str, int] = {}
    for entry in rows:
        counts[entry.kind] = counts.get(entry.kind, 0) + 1
    out = {**paging, "dictionary": str(path), "counts": counts,
           "sources": {"read": found.read, "total": found.total}}
    if needles:
        out["unmatched"] = [text for text in needles if text not in hit]
    if removed is not None:
        out["since"] = removed.as_dict()
    if found.partial:
        out["partial"] = True
        out["note"] = i18n.t("translate.unused.partial", seconds=f"{float(budget_seconds):g}",
                             read=found.read, total=found.total)
    elif removed is None and not needles:
        out["note"] = i18n.t("translate.unused.textual", option="since")
    if compact:
        out["unused"] = [
            {"key": e.key, "kind": e.kind, "file": e.file, "line": e.line} for e in page
        ]
    else:
        out["unused"] = [entry.as_dict() for entry in page]
    if prune and not found.partial:
        # The whole filtered set goes, whatever the page: `limit` shapes the listing only. A
        # call with `limit: 5` used to take five orphans of seventy-one and leave the rest to
        # a `truncated` nobody reads after a removal.
        selected = {(e.kind, e.key) for e in rows}
        # The writer removes every occurrence of a selected key, repeated declarations
        # included. Count those same physical entries.
        by_kind: dict[str, int] = {}
        by_file: dict[str, int] = {}
        for entry in found.entries:
            if (entry.kind, entry.key) in selected:
                by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
                by_file[entry.file] = by_file.get(entry.file, 0) + 1
        result = entries_module.write_entries(
            path, [{"key": key, "kind": kind, "value": ""} for kind, key in sorted(selected)],
        ) if selected else {"removed": 0}
        out["removed"] = result["removed"]
        out["pruned"] = {"keys": len(selected), "by_kind": by_kind, "by_file": by_file}
        if compact is not False:
            out.pop("unused", None)
    return out


@mcp.tool()
def translate_redundant(
    root: str,
    filter: str = "",
    limit: int = 50,
    offset: int = 0,
    prune: bool = False,
) -> dict:
    """Entries the PLATFORM answers itself - the pass comes out the same word for word without them.

    The mirror of translate_unused: there a key the project no longer carries, here one it
    carries where the platform's own tables spell the very same word. Such an entry is
    invisible by construction - nothing is missing, nothing collides, the tree builds - and
    that is exactly why it is worth naming: while it stands, whatever the platform data or
    this engine fails to answer stays hidden behind it. One live dictionary spelled the
    languages of its project that way, and the half-translated enumeration behind that pair
    was found by a test on an empty dictionary, never by the project itself.

    root   - the project directory (a root without a dictionary next to or above it is
             refused with the places looked at);
    filter - a substring of the key OR of the value;
    limit/offset - the page (limit 0 means all); a cut page says so in `truncated`;
    prune  - REMOVE the entries from the dictionary files (off by default). `filter` selects
             them - all of them, whatever the page; `pruned.keys` counts the pairs removed,
             `removed` the physical occurrences.

    The verdict is EVIDENCE, not a second reading of the tables: an entry is listed only when
    every place it answered would have come out the same without it, which is the same ground
    the dictionary defects of translate_status rest on. So this runs a full pass over the
    project, while translate_unused reads the sources textually. An entry the project never
    uses is not listed here at all - that is the orphan question, and translate_unused
    answers it.
    """
    from xbsl.translation import cli as translate_cli
    from xbsl.translation import entries as entries_module

    project, dictionary, error = translate_cli.load_for_tools(root)
    if error:
        return {"error": error}
    path = translate_cli.dictionary_path_for(project)
    needle = (filter or "").casefold()
    rows = [
        entry for entry in entries_module.echoed_entries(project, path, dictionary)
        if not needle or needle in entry.key.casefold() or needle in entry.value.casefold()
    ]
    page, paging = entries_module.page_of(rows, limit, offset)
    out = {**paging, "dictionary": str(path),
           "redundant": [entry.as_dict() for entry in page]}
    if rows:
        out["note"] = i18n.t("translate.redundant.note")
    if prune:
        # The whole filtered set, whatever the page - the same rule as translate_unused.
        selected = {(e.kind, e.key) for e in rows}
        removed = entries_module.write_entries(
            path, [{"key": key, "kind": kind, "value": ""} for kind, key in sorted(selected)],
        ) if selected else {"removed": 0}
        out["removed"] = removed["removed"]
        out["pruned"] = {"keys": len(selected)}
    return out


@mcp.tool()
def translate_drift(root: str, filter: str = "", limit: int = 50, offset: int = 0) -> dict:
    """Phrases whose translation names a name otherwise than the name's own pair.

    A phrase entry translates a comment line whole, names included, and nothing ties those
    names to the tokens section: a token renamed after the phrase was written, or a line
    translated as prose, leaves the English comment naming something the English tree does
    not have. The tree builds, so the strict gate stays silent; the only trace was a finding
    of `comment/unknown-name` on the English tree, pointing at the comment, not at the entry.

    root   - the project directory (a root without a dictionary next to or above it is
             refused with the places looked at);
    filter - a substring of the name, the comment line, its translation or a name it says
             instead;
    limit/offset - the page (limit 0 means all); a cut page says so in `truncated`.

    Each row: `name` (as the line writes it), `expected` (the token pair first, then the
    platform's English spellings), `found` (the names the translation says instead - Latin
    names that are neither a token value nor a word of the platform data), `key` and `value`
    of the phrase, and the `file` and `line` of the entry. The check reads the dictionary
    alone. A translation that renders the name in plain words names nothing and is not
    listed: there is nothing to rename there.
    """
    from xbsl.translation import cli as translate_cli
    from xbsl.translation import entries as entries_module

    project, dictionary, error = translate_cli.load_for_tools(root)
    if error:
        return {"error": error}
    path = translate_cli.dictionary_path_for(project)
    rows = translate_cli.drift_rows(path, dictionary, filter or "")
    page, paging = entries_module.page_of(rows, limit, offset)
    out = {**paging, "dictionary": str(path), "drift": page}
    if rows:
        out["note"] = i18n.t("translate.drift.note")
    return out


@mcp.tool()
def translate_set(root: str, edits: list[dict] | None = None, edits_file: str = "",
                  target: str = "", comment: str = "") -> dict:
    """Write entries into the dictionary: add new ones, correct existing ones, remove a value.

    root   - the project directory (a root without a dictionary next to or above it is
             refused with the places looked at - the tools never start a dictionary);
    edits_file - a FILE with the batch, and the way to send one of any size: either the
             dictionary's own yaml format (tokens/phrases/literals sections, the same
             quoting as the dictionary files, an empty value removes the entry) or the
             JSON list below. Combines with inline `edits` (the file goes first).
    edits  - [{key, value, kind}]; `kind` is 'token' (default), 'phrase' or 'literal'. The key
             AND the value of a literal are the text between the quotes exactly as the source
             writes it - interpolations and escaping alike: an inner quote is \\", a backslash
             is \\\\, a line break is \\n. Escape once, the way the code already does, never
             twice; the code inside an interpolation is translated by the ordinary pass, and a
             value that is not a literal body comes back in `refused` instead of being
             written. A phrase goes by the OPPOSITE convention: its key is one comment line
             as it stands, with no escaping and no padding, because that is the text the pass
             compares against. A key escaped the literal way is written by the spelling that
             will actually fire and listed in `normalized`; one that spans lines comes back in
             `refused`. An empty value REMOVES the entry - a half-filled stub is not a
             translation.
    target - filename without a path for NEW entries (default 090-manual.yaml). An entry that already
             exists is corrected where it lives, whatever the target says - in every place
             the dictionary declares it, so a copy of the key keeps the value it shares.
    comment - the head line a NEWLY created file gets: say what the batch is for ("Names of
             the feature icons"), since only the caller knows. Without it the file gets a
             neutral line naming no author.
    The answer carries `collisions` when a value written here is ALREADY the translation of
    another name of the same scope: two names under one word is what the platform refuses on
    apply, and the entry is written rather than blocked - a qualified key (`<Owner>.<Name>`)
    is exactly how one word is deliberately given to two owners.
    It carries `platform_names` when a KEY is a word the platform itself carries, which a pair
    renames along with the project's own: `clash` is 'type' - where nothing but renaming the
    project's node repairs it - or 'member', where `spellings` holds the value to use, the one
    the platform gives that member. Written rather than blocked too: what makes a key spelled
    like a platform type fatal is a TYPE the project declares under that spelling, and only a
    pass over the project sees one - `translate --strict` judges it there.
    A key may be qualified (`<Owner>.<Name>`) to hold inside one namespace only - that is how
    a word gets one spelling as a dictionary key or a component property and another globally.
    """
    from xbsl.translation import cli as translate_cli
    from xbsl.translation import entries as entries_module

    project, _dictionary, error = translate_cli.load_for_tools(root)
    if error:
        return {"error": error}
    path = translate_cli.dictionary_path_for(project)
    batch: list[dict] = []
    if edits_file:
        try:
            batch.extend(entries_module.read_edits_file(Path(edits_file)))
        except (OSError, ValueError) as exc:
            return {"error": i18n.t("translate.set-unreadable", error=exc)}
    batch.extend(edits or [])
    try:
        result = entries_module.write_entries(
            path, batch, target=target or entries_module.DEFAULT_TARGET,
            comment=comment,
        )
    except (OSError, ValueError) as exc:
        return {"error": str(exc)}
    return {**result, "dictionary": str(path)}


_forbid_unknown_arguments()


def main() -> None:
    # The server takes no flags, but --help must still answer as a command: without a parser
    # `xbsl mcp --help` started the server and waited on stdin - a hang, not a help screen.
    parser = i18n.ArgumentParser(
        prog="xbsl mcp",
        description=i18n.t("cli.help.mcp.description"),
        epilog=i18n.t("cli.help.mcp.epilog"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # `xbsl-mcp --no-supervisor` reaches this parser through a stub made by an older release.
    parser.add_argument(mcp_supervisor.NO_SUPERVISOR, action="store_true", help=argparse.SUPPRESS)
    parser.parse_args()
    # The journal answers what "Transport closed" on the client side cannot: whether the
    # server failed, the client closed its end, or a self-update stopped the process.
    mcpjournal.record("start", version=__version__, parent=os.getppid(), executable=sys.executable)
    # The code as it was loaded: a failure later is checked against it (xbsl/freshness.py).
    freshness.remember()
    try:
        mcp.run()
    except KeyboardInterrupt:
        mcpjournal.record("exit", reason="interrupted")
        raise
    except BaseException as exc:
        mcpjournal.record("exit", reason="failed", error=f"{type(exc).__name__}: {exc}"[:500])
        raise
    mcpjournal.record("exit", reason="input-closed")


if __name__ == "__main__":
    main()
