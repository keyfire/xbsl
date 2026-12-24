"""Command-line entry point: xbsl / python -m xbsl."""

from __future__ import annotations

import argparse
import json
from collections import Counter
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import NamedTuple

from xbsl import (
    __version__, baseline, cijob, dataset, engine, environment, i18n, plugins, report, rundiff,
)
from xbsl import lint_scope, storage_cli
from xbsl.templates import DEFAULT_FILE as DEFAULT_TEMPLATES_FILE


def discover(paths: list[str]) -> list[Path]:
    """Collect source files (.xbsl, .yaml, .xbql and the resources) under the given paths.

    The query file of a virtual table is collected too: it is the only place where the
    query language lives outside a `Запрос{ ... }` block, and until it was collected the
    query rules had nothing to look at there - an unknown table in such a file was found by
    nobody but the server compiler.

    The `.css`, `.js`, `.svg` and `.html` files of a `Resources` folder are collected as well:
    a project ships them to the browser as they are, so the prose in them is read by the
    same people and holds to the same typography. Only the typography rules look at such a
    file; the rest of the checks are about a module and an element description.
    """
    out: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file():
            if engine.is_source_file(p):
                out.append(p)
        elif p.is_dir():
            out.extend(engine.find_sources(p, "*.xbsl"))
            out.extend(engine.find_sources(p, "*.yaml"))
            out.extend(engine.find_sources(p, f"*{engine.QUERY_SUFFIX}"))
            out.extend(engine.find_resources(p))
    # Uniquify, preserving order
    seen: set[Path] = set()
    uniq: list[Path] = []
    for f in out:
        rp = f.resolve()
        if rp not in seen:
            seen.add(rp)
            uniq.append(f)
    return uniq


#: The project descriptor in both spellings the platform accepts.
_PROJECT_FILES = ("Проект.yaml", "Project.yaml")


class _Roots:
    """The nearest project root above a folder: the folder itself, then upwards.

    A run of a whole project asks this for every file, and the files of one folder share the
    answer: every folder on the way up is asked once and remembered.
    """

    def __init__(self) -> None:
        self._known: dict[Path, Path | None] = {}

    def of(self, folder: Path) -> Path | None:
        """The root for a RESOLVED folder, or None when no folder above it holds a descriptor."""
        walked: list[Path] = []
        found: Path | None = None
        current = folder
        while True:
            if current in self._known:
                found = self._known[current]
                break
            walked.append(current)
            if any((current / name).is_file() for name in _PROJECT_FILES):
                found = current
                break
            if current.parent == current:
                break
            current = current.parent
        for folder_on_the_way in walked:
            self._known[folder_on_the_way] = found
        return found


class ProjectPart(NamedTuple):
    """One project root of a run and what the check reads for it (split_by_project).

    `root` - the folder holding the project descriptor, resolved; None for the sources that
    lie in no project. `asked` - the requested paths this root answers for: the reach of its
    baseline and the start of the search for its CI job. `files` and `requested` - what is
    loaded and the subset reported on, None when the whole load is reported (see
    discover_with_context).
    """

    root: Path | None
    asked: list[str]
    files: list[Path]
    requested: list[Path] | None

    @property
    def counted(self) -> list[Path]:
        """The files a report counts: the requested ones, or the whole load."""
        return self.requested if self.requested is not None else self.files


def _with_context(root: Path | None, asked: list[str], owned: list[Path],
                  roots: _Roots) -> ProjectPart:
    """The part of one root: its requested files plus the rest of its project as context.

    With context added, every file of the run is RESOLVED, the requested ones included. The
    context comes from the resolved project root, and a requested path left as typed (relative
    to the working directory, another letter case, a `..` in it) lies under no folder of that
    root: the placement model found no subsystem for it and code/foreign-not-public took the
    module for the project module, the resources of the project were not found for it - a list
    of four files of a subsystem got ten false visibility findings a tree run did not have.
    The requested paths keep the typed form, and the narrowing reports under it.

    A project nested inside another one is a root of its own: its files are not the context
    of the outer project.
    """
    if root is None:
        return ProjectPart(None, asked, owned, None)
    resolved = [f.resolve() for f in owned]
    seen = set(resolved)
    added: list[Path] = []
    for pattern in ("*.xbsl", "*.yaml"):
        for f in engine.find_sources(root, pattern):
            rp = f.resolve()
            if rp not in seen and roots.of(rp.parent) == root:
                seen.add(rp)
                added.append(f)
    if not added:
        return ProjectPart(root, asked, owned, None)
    return ProjectPart(root, asked, resolved + added, owned)


def _asked_by_root(paths: list[str], groups: dict[Path | None, list[Path]],
                   roots: _Roots) -> dict[Path | None, list[str]]:
    """The requested paths each root of a split run answers for.

    A path inside a project (or the project folder itself) belongs to that project. A folder
    above the projects it holds - the parent of two worktrees - stands for each of them by
    its root, and for the sources outside every project by itself; when it holds a project as
    well, by those sources one by one, so the reach of the rest does not take in the project.
    A project nested in the folder of another answers for itself by its root too.
    """
    asked: dict[Path | None, list[str]] = {root: [] for root in groups}
    loose = [(f, f.resolve()) for f in groups.get(None, [])]
    for raw in paths:
        p = Path(raw)
        if p.is_file():
            root = roots.of(p.resolve().parent)
            if root in asked:
                asked[root].append(raw)
            continue
        if not p.is_dir():
            continue
        folder = p.resolve()
        above = roots.of(folder)
        if above is not None and above in asked:
            asked[above].append(raw)
        inner = [root for root in groups if root is not None and folder in root.parents]
        for root in inner:
            asked[root].append(str(root))
        if above is None:
            outside = [str(typed) for typed, real in loose if folder in real.parents]
            if outside:
                asked[None].extend(outside if inner else [raw])
    return asked


def split_by_project(paths: list[str]) -> list[ProjectPart]:
    """The sources under the paths, split by the project root each of them belongs to.

    A source belongs to the nearest folder above it holding a project descriptor; the sources
    outside every project make one part of their own. Every part is checked as a project of
    its own: two worktrees of one project given in one run used to be loaded as ONE project,
    every name came twice, and every name gave a finding - `yaml/id-unique` on each `Id`,
    `code/duplicate-method-body` on each method - while the baseline found above the first file
    judged the files of the other worktree too, and matched none of them.

    The parts come in the order their first source was found. A run over one project (or over
    no project at all) is one part, with the paths as they were given; with nothing to check
    it is one empty part.
    """
    files = discover(paths)
    roots = _Roots()
    folders: dict[Path, Path] = {}
    groups: dict[Path | None, list[Path]] = {}
    for f in files:
        folder = folders.get(f.parent)
        if folder is None:
            folder = folders[f.parent] = f.parent.resolve()
        groups.setdefault(roots.of(folder), []).append(f)
    if len(groups) <= 1:
        root = next(iter(groups), None)
        return [_with_context(root, list(paths), groups.get(root, []), roots)]
    asked = _asked_by_root(paths, groups, roots)
    return [_with_context(root, asked[root], owned, roots) for root, owned in groups.items()]


def discover_with_context(paths: list[str]) -> tuple[list[Path], list[Path] | None]:
    """discover() plus the project context of the requested paths.

    A single file (or a subfolder) of a project does not carry the project-wide context: the
    other objects are unknown, and the project-scope rules would report false findings such as
    yaml/unknown-type on the project's own types. For every requested path that lives inside a
    project (an ancestor directory holds Проект.yaml) the whole project is loaded as well.

    Returns (files, requested): files is what to lint; requested is the explicitly asked-for
    subset the caller must narrow the diagnostics down to (_filter_requested), or None when no
    context was added and the diagnostics need no filtering.

    This is the load of ONE project. The paths of several project roots are split by
    split_by_project, and every surface checks the parts one by one; here they are laid end
    to end, which is how a caller that checks them as one project would read them."""
    parts = split_by_project(paths)
    if len(parts) == 1:
        return parts[0].files, parts[0].requested
    files = [f for part in parts for f in part.files]
    if all(part.requested is None for part in parts):
        return files, None
    return files, [f for part in parts for f in part.counted]


def _context_of(files, requested):
    """The files of a discover_with_context run (or of one part of split_by_project) that
    were loaded for the project picture only: the project rules read them, the file rules
    skip them (engine.run_sources)."""
    if requested is None:
        return None
    wanted = {p.resolve() for p in requested}
    return frozenset(f for f in files if f not in wanted)


def _filter_requested(diagnostics, requested):
    """The diagnostics of the explicitly requested files, under the paths as they were typed:
    the project context loaded by discover_with_context is checked for the cross-file picture,
    not reported on."""
    if requested is None:
        return diagnostics
    return engine.narrow_to_requested(diagnostics, requested)


def baselines_of(parts: list[ProjectPart]) -> list[Path]:
    """The baselines found above the parts (baseline.discover), each file once, in order.

    A command that changes a baseline - adds to it, prunes it - changes one file. Two
    worktrees keep two, and the findings of one of them written into the file of the other
    would name files that file does not know.
    """
    found: dict[Path, Path] = {}
    for part in parts:
        path = baseline.discover(part.counted)
        if path is not None:
            found.setdefault(path.resolve(), path)
    return list(found.values())


def shared_reach(judged: list[tuple[ProjectPart, Path | None]]) -> dict[Path, list[Path]]:
    """The requested paths of all the parts one baseline file judges, by the resolved file.

    Two projects of one checkout keep one baseline, and each part spends the entries of its
    own files. An entry of the other part is not "not checked" for the run as a whole - the
    other part checked it - so the entries nobody checked are counted against this reach.
    """
    reach: dict[Path, list[Path]] = {}
    for part, found in judged:
        if found is not None:
            reach.setdefault(found.resolve(), []).extend(Path(p) for p in part.asked)
    return reach


def nested_roots(part: ProjectPart, parts: list[ProjectPart]) -> list[Path]:
    """The roots of the other parts that lie inside the root of this one.

    A project in the folder of another is a part of its own, and the files under it are its
    own. The reach of the outer part takes them in all the same - it is the outer folder - so
    without this its baseline would call the entries of those files stale: the outer part
    never saw their findings, and a pruning would take the entries of a live debt away.
    """
    if part.root is None:
        return []
    return [other.root for other in parts
            if other.root is not None and part.root in other.root.parents]


def without_nested(stale: list[dict], base_dir: Path,
                   nested: list[Path]) -> tuple[list[dict], int]:
    """The stale entries outside the nested roots, and the suppressions the rest allowed.

    The entries under a nested root are the business of the part of that root (nested_roots);
    the count they allowed leaves the unused count of this part with them.
    """
    if not nested:
        return stale, 0
    kept: list[dict] = []
    allowed = 0
    for entry in stale:
        file = (base_dir / entry["path"]).resolve()
        if any(root in file.parents for root in nested):
            allowed += entry.get("count", 0)
        else:
            kept.append(entry)
    return kept, allowed


class CheckSettings(NamedTuple):
    """What one check runs by: the rule lists, the other systems and the baseline."""

    select: list[str] | None
    ignore: list[str] | None
    enable: list[str] | None
    systems: list[str] | None
    baseline: str | None
    no_baseline: bool

    def with_job(self, job: cijob.CiLint) -> CheckSettings:
        """These settings with the set of a CI job on top.

        Merged, not replaced: `--as-ci --enable style/line-length` is "the job's set plus this
        one", which is how a rule is tried out before it goes into the pipeline. The job's
        baseline stands unless the caller named one or turned the baseline off.
        """
        baseline, no_baseline = self.baseline, self.no_baseline
        if not baseline and not no_baseline:
            baseline, no_baseline = job.baseline_file(), job.no_baseline
        return CheckSettings(
            (self.select or []) + list(job.select), (self.ignore or []) + list(job.ignore),
            (self.enable or []) + list(job.enable),
            (self.systems or []) + list(job.other_systems), baseline, no_baseline,
        )


def _commands_help() -> str:
    """The command list for the help epilog.

    The top-level commands are dispatched by hand in main(): the default mode accepts arbitrary
    paths, so argparse cannot tell "xbsl Форма.xbsl" from a command name and would not build this
    list itself. The names and descriptions come from COMMANDS, the registry main() dispatches
    by, so the list cannot drift apart from the dispatch. The help texts go through i18n.t: the
    language is chosen before build_parser is called.
    """
    entries = [
        (i18n.t(command.label) if command.label else command.name, i18n.t(command.help))
        for command in COMMANDS if not command.scaffold
    ]
    lines = [i18n.t("cli.help.commands.header")]
    lines += [f"  {name:<16}{description}" for name, description in entries]
    lines += ["", "  " + i18n.t("cli.help.commands.scaffold-header")]
    # break_on_hyphens=False: without it the wrapper splits names like add-subsystem in half.
    scaffold = ", ".join(command.name for command in COMMANDS if command.scaffold)
    lines += textwrap.wrap(scaffold, width=74, break_on_hyphens=False,
                           initial_indent="    ", subsequent_indent="    ")
    lines += ["", i18n.t("cli.help.commands.footer")]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    rule_selector = i18n.t("cli.help.meta.rule-selector")  # shared metavar --select/--ignore/--enable
    baseline_file = i18n.t("cli.help.meta.file")  # shared metavar --baseline/--write-baseline
    parser = i18n.ArgumentParser(
        prog="xbsl",
        usage=i18n.t("cli.help.usage"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=i18n.t("cli.help.description"),
        epilog=_commands_help(),
    )
    parser.add_argument("paths", nargs="*", default=["."], help=i18n.t("cli.help.paths"))
    parser.add_argument(
        "--select",
        metavar=rule_selector,
        action="append",
        help=i18n.t("cli.help.select"),
    )
    parser.add_argument(
        "--ignore",
        metavar=rule_selector,
        action="append",
        help=i18n.t("cli.help.ignore"),
    )
    parser.add_argument(
        "--enable",
        metavar=rule_selector,
        action="append",
        help=i18n.t("cli.help.enable"),
    )
    parser.add_argument(
        "--other-system",
        metavar=i18n.t("cli.help.meta.system"),
        action="append",
        help=i18n.t("cli.help.other-system"),
    )
    parser.add_argument(
        "--as-ci",
        nargs="?",
        const="",
        metavar=baseline_file,
        help=i18n.t("cli.help.as-ci"),
    )
    parser.add_argument(
        "--as-ci-job",
        metavar=i18n.t("cli.help.meta.job"),
        help=i18n.t("cli.help.as-ci-job"),
    )
    parser.add_argument(
        "--baseline",
        metavar=baseline_file,
        help=i18n.t("cli.help.baseline"),
    )
    parser.add_argument(
        "--write-baseline",
        metavar=baseline_file,
        help=i18n.t("cli.help.write-baseline"),
    )
    parser.add_argument(
        "--no-baseline",
        action="store_true",
        help=i18n.t("cli.help.no-baseline"),
    )
    parser.add_argument(
        "--stale-baseline",
        action="store_true",
        help=i18n.t("cli.help.stale-baseline"),
    )
    parser.add_argument(
        "--prune-baseline",
        action="store_true",
        help=i18n.t("cli.help.prune-baseline"),
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help=i18n.t("cli.help.fix"),
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=0,
        metavar="N",
        help=i18n.t("cli.help.jobs"),
    )
    parser.add_argument(
        "--list-rules", action="store_true", help=i18n.t("cli.help.list-rules")
    )
    parser.add_argument(
        "--rules-filter", default="", metavar=i18n.t("cli.help.meta.word"),
        help=i18n.t("cli.help.rules-filter"),
    )
    parser.add_argument(
        "--where",
        action="store_true",
        help=i18n.t("cli.help.where"),
    )
    parser.add_argument(
        "--element-version",
        metavar=i18n.t("cli.help.meta.version"),
        help=i18n.t("cli.help.element-version"),
    )
    parser.add_argument(
        "--data-dir",
        metavar=i18n.t("cli.help.meta.dir"),
        help=i18n.t("cli.help.data-dir"),
    )
    parser.add_argument(
        "--lang",
        choices=i18n.LANGS,
        help=i18n.t("cli.help.lang"),
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "codeclimate"),
        default="text",
        help=i18n.t("cli.help.format"),
    )
    parser.add_argument(
        "--out",
        metavar=i18n.t("cli.help.meta.file"),
        help=i18n.t("cli.help.out"),
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help=i18n.t("cli.help.summary"),
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help=i18n.t("cli.help.compact"),
    )
    parser.add_argument("--since", help=i18n.t("cli.help.since"))
    parser.add_argument(
        "--compare",
        metavar=i18n.t("cli.help.meta.file"),
        help=i18n.t("cli.help.compare"),
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help=i18n.t("cli.help.stdin"),
    )
    parser.add_argument(
        "--index",
        action="store_true",
        help=i18n.t("cli.help.index"),
    )
    parser.add_argument(
        "--filename",
        metavar=i18n.t("cli.help.meta.name"),
        help=i18n.t("cli.help.filename"),
    )
    data_note = ""
    try:
        data_note = (
            f" (данные Элемента: {dataset.default_version()}; "
            f"доступно: {', '.join(dataset.available_versions())})"
        )
    except dataset.DatasetError:
        pass
    # Надстройки называются с версиями: два окружения с разъехавшимися надстройками
    # отвечают на одном файле по-разному, и раньше на это ничто не указывало.
    plugin_note = ""
    listed = ", ".join(f"{p['name']} {p['version']}" for p in plugins.installed())
    if listed:
        plugin_note = "; " + i18n.t("cli.version.plugins", list=listed)
    # The copy that answers, last on the line and still on the FIRST line: the version is
    # read with `| head -1`, and a worktree, an editable checkout and a release print the same
    # number (see environment.location).
    location_note = "; " + i18n.t("cli.version.location", path=environment.location())
    parser.add_argument("--version", action="version", help=i18n.t("cli.help.version"),
                        version=f"xbsl {__version__}{data_note}{plugin_note}{location_note}")
    return parser


def _parse_set(values: list[str] | None) -> set[str] | None:
    # action="append" collects repeated flags; each value may itself be a comma-separated list.
    if not values:
        return None
    parts = {part.strip() for value in values for part in value.split(",") if part.strip()}
    return parts or None


def _parse_systems(values: list[str] | None) -> list[str]:
    """The `--other-system` names in their order; a value may list several, comma-separated."""
    return [part.strip() for value in values or () for part in value.split(",") if part.strip()]


def _emit_report(text: str, out: str | None) -> None:
    """Print the check report to stdout, or write it to `out`.

    The file route exists because on Windows the shell redirection
    (`> file` in PowerShell) prefixes the output with a BOM, and a
    `json.load` of the result refuses it. The file is written as UTF-8
    without BOM with `\\n` newlines.
    """
    if not out:
        print(text)
        return
    Path(out).write_text(text + "\n", encoding="utf-8", newline="\n")


#: The metadata scaffolding in the order the help and the reference list it: one family
#: sharing a parser (_scaffold_parser) and a handler (_scaffold_main) across every name.
_META_COMMANDS = (
    "new-project", "new-object", "add-field", "add-route", "add-method", "add-form",
    "add-subsystem", "add-dependency", "add-localization", "set-localization",
    "set-field-property",
    "rename-object", "delete-object", "move-object", "rename-package",
    "move-resource", "rename-resource-folder", "delete-resource-folder", "set-access",
    "object-info", "project-info", "resource-references", "unused-resources",
    "localization-info", "form-tree", "form-edit", "form-handlers",
)


def _selfupdate_parser() -> argparse.ArgumentParser:
    from xbsl.selfupdate import STOP_MODES, STOP_SERVERS

    parser = i18n.ArgumentParser(prog="xbsl self-update",
                                 description=i18n.t("cli.help.commands.self-update"))
    parser.add_argument("--version", help=i18n.t("cli.help.selfupdate-version"))
    # The bare flag stops the servers alone; the running commands of other sessions are ended
    # only when asked for by name, `--stop-holders=all`.
    parser.add_argument("--stop-holders", nargs="?", const=STOP_SERVERS, choices=STOP_MODES,
                        help=i18n.t("cli.help.selfupdate-stop"))
    return parser


def _selfupdate_main(argv: list[str]) -> int:
    # Updating by unpacking the wheel - safe while the exe files are held by LSP/MCP processes.
    from xbsl import selfupdate

    args = _selfupdate_parser().parse_args(argv)
    try:
        old, new = selfupdate.self_update(version=args.version, stop=args.stop_holders or "",
                                          log=lambda msg: print(msg, file=sys.stderr))
    except selfupdate.SelfUpdateError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"updated": old != new, "from": old, "to": new}, ensure_ascii=False))
    return 0


def _fold_parser() -> argparse.ArgumentParser:
    parser = i18n.ArgumentParser(prog="xbsl fold-comments",
                                 description=i18n.t("cli.help.commands.fold-comments"))
    parser.add_argument("paths", nargs="+", help=i18n.t("cli.help.fold-paths"))
    parser.add_argument("--write", action="store_true", help=i18n.t("cli.help.fold-write"))
    parser.add_argument("--all", action="store_true", dest="take_proposed",
                        help=i18n.t("cli.help.fold-all"))
    parser.add_argument("--format", choices=("text", "json"), default="text",
                        help=i18n.t("cli.help.fold-format"))
    parser.add_argument("--compact", action="store_true", help=i18n.t("cli.help.fold-compact"))
    return parser


def _fold_compact_text(short: dict) -> None:
    """The short report of a fold in words: the files with the most moves, the moves worth a
    look, the files the audit stopped - what a dry run over a whole tree is read for."""
    for rel, counted in short["by_file"].items():
        said = ", ".join(f"{i18n.t(f'fold.action.{action}')} {count}"
                         for action, count in counted.items() if count)
        print(f"{rel}: {said}")
    if short.get("by_file_hint"):
        print(short["by_file_hint"])
    for line in short["review"]:
        print(f"  {line}")
    if short.get("review_hint"):
        print(short["review_hint"])
    for stopped in short["audit"]:
        for problem in stopped["audit"]:
            print(f"  ! {stopped['file']}: {problem}")


def _fold_main(argv: list[str]) -> int:
    """`xbsl fold-comments`: show, and with --write apply, the fold of the yaml comments."""
    import difflib

    from xbsl import commentfold

    args = _fold_parser().parse_args(argv)
    files = [path for path in discover(args.paths) if path.suffix.lower() == ".yaml"]
    folds = commentfold.fold_paths(files, take_proposed=args.take_proposed)
    written = commentfold.write_folds(folds) if args.write else 0
    counts = Counter(
        (move.kind, move.action) for fold in folds for move in fold.moves
    )
    if args.format == "json":
        # The MCP tool meta_fold_comments answers with the same report, `compact` included.
        full = (commentfold.compact_report if args.compact else commentfold.report)(folds, written)
        print(json.dumps(full, ensure_ascii=False, indent=1))
        return 0
    if args.compact:
        _fold_compact_text(commentfold.compact_report(folds, written))
    for fold in [] if args.compact else folds:
        print(fold.rel)
        for move in fold.moves:
            where = f" -> {move.target_line}" if move.target_line else ""
            subject = f" `{move.subject}`" if move.subject else ""
            action = i18n.t(f"fold.action.{move.action}")
            print(f"  {move.line}: {i18n.t(f'fold.kind.{move.kind}')}{subject}{where} - {action}")
            if move.reason:
                print(f"      {i18n.t(move.reason)}")
            for note in move.notes:
                print(f"      {note}")
        for problem in fold.audit:
            print(f"  ! {problem}")
        if fold.changed and not args.write:
            original = Path(fold.rel).read_bytes().decode("utf-8")
            print("".join(difflib.unified_diff(
                original.splitlines(keepends=True), fold.text.splitlines(keepends=True),
                fromfile=fold.rel, tofile=fold.rel,
            )))
    applied = sum(count for (_kind, action), count in counts.items() if action == "applied")
    proposed = sum(count for (_kind, action), count in counts.items() if action == "proposed")
    left = sum(count for (_kind, action), count in counts.items() if action == "left")
    key = "fold.summary.written" if args.write else "fold.summary.dry"
    print(i18n.t(key, files=len(folds), written=written, applied=applied, proposed=proposed,
                 left=left))
    return 0


def _mcplog_parser() -> argparse.ArgumentParser:
    parser = i18n.ArgumentParser(prog="xbsl mcp-log",
                                 description=i18n.t("cli.help.commands.mcp-log"))
    parser.add_argument("--last", type=int, default=20, help=i18n.t("cli.help.mcplog-last"))
    parser.add_argument("--json", action="store_true", help=i18n.t("cli.help.mcplog-json"))
    return parser


def _mcplog_line(event: dict) -> str:
    """One journal event in words: the time, the writing process and what happened."""
    kind = event.get("event")
    if kind == "start":
        text = i18n.t("mcplog.start", version=event.get("version", "?"),
                      parent=event.get("parent", "?"))
    elif kind == "exit":
        reason = event.get("reason", "")
        if reason == "failed":
            text = i18n.t("mcplog.exit.failed", error=event.get("error", ""))
        elif reason in ("input-closed", "interrupted"):
            text = i18n.t(f"mcplog.exit.{reason}")
        else:
            text = i18n.t("mcplog.unknown", event=f"exit {reason}")
    elif kind == "stopped":
        text = i18n.t("mcplog.stopped", target=event.get("target", "?"),
                      name=event.get("name", ""), reason=event.get("reason", ""))
    elif kind == "stale":
        # Written by the server that found the engine on disk replaced under it
        # (xbsl/freshness.py): a version on disk it refuses over, plugins it answers with a
        # warning over, sources changed under a failing call, or data files it read that
        # changed since.
        reason = event.get("reason")
        key = f"mcplog.stale.{reason}" if reason in ("sources", "plugins", "data") else (
            "mcplog.stale.version")
        error = event.get("error")
        changes = ""
        if reason == "plugins":
            from xbsl import freshness

            changes = freshness.plugin_changes(event.get("changed") or []) or (
                f"{event.get('loaded', '?')} -> {event.get('on_disk', '?')}")
        elif reason == "data":
            from xbsl import freshness

            changes = freshness.data_changes(event) or "?"
        text = i18n.t(key, loaded=event.get("loaded", "?"), on_disk=event.get("on_disk", "?"),
                      tool=event.get("tool", "?"), changes=changes)
        if error:
            text += "; " + i18n.t("mcplog.stale.error", error=error)
    elif kind == "restart":
        # Written by the supervisor (xbsl/mcp_supervisor.py): the worker it retires and why.
        reason = event.get("reason")
        if reason in ("version", "sources", "plugins", "data", "exited"):
            cause = i18n.t(f"mcplog.restart.{reason}", loaded=event.get("loaded", "?"),
                           on_disk=event.get("on_disk", "?"), code=event.get("code", "?"))
            text = i18n.t("mcplog.restart", target=event.get("target", "?"), cause=cause)
        else:
            text = i18n.t("mcplog.unknown", event=f"restart {reason}")
    elif kind == "protocol":
        # Written by the supervisor: a new worker agreed on another protocol version than the
        # one the client was answered at the start of its session.
        text = i18n.t("mcplog.protocol", target=event.get("target", "?"),
                      worker=event.get("worker", "?"), client=event.get("client", "?"))
    else:
        text = i18n.t("mcplog.unknown", event=kind)
    return f"{event.get('time', '?')}  pid {event.get('pid', '?')}  {text}"


def _mcplog_main(argv: list[str]) -> int:
    from xbsl import mcpjournal

    args = _mcplog_parser().parse_args(argv)
    events = mcpjournal.read(max(args.last, 0))
    if args.json:
        for event in events:
            print(json.dumps(event, ensure_ascii=False))
        return 0
    print(i18n.t("mcplog.path", path=mcpjournal.journal_path()))
    if not events:
        print(i18n.t("mcplog.empty"))
    for event in events:
        print(_mcplog_line(event))
    return 0


def _baseline_parser() -> argparse.ArgumentParser:
    parser = i18n.ArgumentParser(
        prog="xbsl baseline",
        description=i18n.t("cli.help.bl.description"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("add", help=i18n.t("cli.help.bl.add"))
    p.add_argument("paths", nargs="+", help=i18n.t("cli.help.bl.paths"))
    p.add_argument("--rule", metavar=i18n.t("cli.help.meta.rule-selector"), action="append",
                   required=True, help=i18n.t("cli.help.bl.rule"))
    p.add_argument("--reason", help=i18n.t("cli.help.bl.reason"))
    p.add_argument("--baseline", metavar=i18n.t("cli.help.meta.file"),
                   help=i18n.t("cli.help.bl.baseline"))
    p.add_argument("--format", choices=("text", "json"), default="text",
                   help=i18n.t("cli.help.bl.format"))
    p.add_argument("--jobs", type=int, default=0, metavar="N", help=i18n.t("cli.help.jobs"))
    p.add_argument("--lang", choices=i18n.LANGS, help=i18n.t("cli.help.lang"))
    p.add_argument("--element-version", metavar=i18n.t("cli.help.meta.version"),
                   help=i18n.t("cli.help.element-version"))
    p.add_argument("--data-dir", metavar=i18n.t("cli.help.meta.dir"),
                   help=i18n.t("cli.help.data-dir"))
    return parser


def _baseline_main(argv: list[str]) -> int:
    """xbsl baseline add: append the findings of one rule to the baseline and nothing else.

    The run is the check mode's: the project context of the paths is loaded, the findings
    are narrowed to the requested paths, the baseline is the one named or the project's
    own. Only the selected rules run - the command adds one kind of debt, not a snapshot.
    """
    i18n.set_lang(i18n.lang_from_argv(argv))
    args = _baseline_parser().parse_args(argv)
    i18n.set_lang(args.lang)
    if args.data_dir:
        dataset.set_data_root(args.data_dir)
    if args.element_version:
        dataset.set_version(args.element_version)
    try:
        dataset.resolve_version()
    except dataset.DatasetError as exc:
        print(i18n.t("cli.data-error", error=exc), file=sys.stderr)
        return 2

    from xbsl.engine import active_rules, run_parallel

    select = _parse_set(args.rule) or set()
    # A selector nothing answers to is a typo, and a typo must not pass for "nothing new".
    unknown = [s for s in sorted(select) if not active_rules({s})]
    if unknown:
        print(i18n.t("cli.baseline-unknown-rule", rule=", ".join(unknown)), file=sys.stderr)
        return 2
    missing = [p for p in args.paths if not Path(p).exists()]
    if missing:
        print(i18n.t("cli.missing-paths", paths=", ".join(f"'{p}'" for p in missing)),
              file=sys.stderr)
        return 2
    parts = split_by_project(args.paths)
    if not any(part.files for part in parts):
        print(i18n.t("cli.nothing-collected", paths=", ".join(f"'{p}'" for p in args.paths)),
              file=sys.stderr)
        return 2
    if args.baseline:
        target: Path | None = Path(args.baseline)
    else:
        found = baselines_of(parts)
        if len(found) > 1:
            print(i18n.t("cli.baseline-several", paths=", ".join(str(p) for p in found)),
                  file=sys.stderr)
            return 2
        target = found[0] if found else None
    if target is None:
        print(i18n.t("cli.baseline-none-to-extend"), file=sys.stderr)
        return 2
    try:
        data = baseline.load(target)
    except baseline.BaselineError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # Each project root on its own, as the check mode runs them.
    diagnostics = [
        d for part in parts
        for d in _filter_requested(
            run_parallel(part.files, select=select, jobs=args.jobs,
                         element_version=args.element_version or None,
                         context=_context_of(part.files, part.requested)),
            part.requested,
        )
    ]
    added = baseline.add_entries(data, diagnostics, target.parent, reason=args.reason)
    if added:
        baseline.save(target, data)
    findings = sum(entry["count"] for entry in added)
    if args.format == "json":
        print(json.dumps({"baseline": str(target), "added": added, "findings": findings,
                          "written": bool(added)}, ensure_ascii=False))
        return 0
    for entry in added:
        print(i18n.t("cli.baseline-added-entry", path=entry["path"], rule=entry["rule"],
                     count=entry["count"], message=entry["message"]))
    if added:
        print(i18n.t("cli.baseline-added", path=target, count=findings, entries=len(added)))
    else:
        print(i18n.t("cli.baseline-nothing-to-add", path=target))
    return 0


def _templates_parser() -> argparse.ArgumentParser:
    parser = i18n.ArgumentParser(
        prog="xbsl templates",
        description=i18n.t("cli.help.tpl.description"),
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p = sub.add_parser("list", help=i18n.t("cli.help.tpl.list"))
    p.add_argument("--format", choices=("text", "json"), default="text",
                   help=i18n.t("cli.help.tpl.list-format"))

    p = sub.add_parser("export", help=i18n.t("cli.help.tpl.export"))
    p.add_argument("--output", required=True, help=i18n.t("cli.help.tpl.export-output"))
    p.add_argument("--custom-only", action="store_true",
                   help=i18n.t("cli.help.tpl.export-custom-only"))

    p = sub.add_parser("import", help=i18n.t("cli.help.tpl.import"))
    p.add_argument("source", help=i18n.t("cli.help.tpl.import-source"))

    sub.add_parser("save", help=i18n.t("cli.help.tpl.save"))

    # Every subcommand takes --file: on the parent, argparse would demand it BEFORE the
    # subcommand ("templates --file X import Y") - that reads backwards and is easy to forget.
    for sp in sub.choices.values():
        sp.add_argument(
            "--file", default=DEFAULT_TEMPLATES_FILE,
            help=i18n.t("cli.help.tpl.file", path=DEFAULT_TEMPLATES_FILE),
        )
    return parser


def _template_row(t, builtin_names: set[str]) -> dict:
    from xbsl import templates as tpl

    return {
        "name": t.name,
        "trigger": t.trigger,
        "prefix": t.prefix,
        "title": t.title,
        "description": t.description,
        "category": t.category,
        "contexts": list(t.contexts),
        "environments": list(t.environments),
        "pattern": t.pattern,
        "preview": tpl.preview(t.pattern),
        "isAutoinsertable": t.autoinsertable,
        "builtin": t.name in builtin_names,
    }


def _templates_main(argv: list[str]) -> int:
    from xbsl import templates as tpl

    args = _templates_parser().parse_args(argv)
    path = Path(args.file)
    try:
        builtin = tpl.load_builtin()
        custom = tpl.load_file(path) if path.exists() else []
        merged = tpl.merge(builtin, custom)
        builtin_names = {t.name for t in builtin} - {t.name for t in custom}

        if args.action == "list":
            rows = [_template_row(t, builtin_names) for t in merged]
            if args.format == "json":
                print(json.dumps({"templates": rows, "file": str(path)}, ensure_ascii=False))
                return 0
            for row in rows:
                mark = " " if row["builtin"] else "*"
                print(f"{mark} {row['trigger']:<20} {row['title']:<40} {row['category']}")
            print(f"\nВсего: {len(rows)} (пользовательских: "
                  f"{sum(0 if r['builtin'] else 1 for r in rows)}); файл: {path}")
            return 0

        if args.action == "export":
            chosen = custom if args.custom_only else merged
            Path(args.output).write_text(tpl.dumps(chosen), encoding="utf-8", newline="")
            print(json.dumps({"exported": len(chosen), "output": args.output}, ensure_ascii=False))
            return 0

        if args.action == "import":
            incoming = tpl.load_file(Path(args.source))
            # Only what differs from the builtin set is stored: an import of our own export
            # must not freeze a copy of every builtin template into the user's file, or the
            # next release would not reach them.
            builtin_by_name = {t.name: t for t in builtin}
            fresh = [t for t in incoming if builtin_by_name.get(t.name) != t]
            saved = tpl.merge(custom, fresh)
            path.write_text(tpl.dumps(saved), encoding="utf-8", newline="")
            print(json.dumps(
                {"imported": len(fresh), "skipped": len(incoming) - len(fresh),
                 "total": len(saved), "file": str(path)},
                ensure_ascii=False,
            ))
            return 0

        # save - the panel sends the whole set it edited; we validate before writing.
        incoming = tpl.loads(sys.stdin.read(), path="<stdin>")
        builtin_by_name = {t.name: t for t in builtin}
        fresh = [t for t in incoming if builtin_by_name.get(t.name) != t]
        if fresh:
            path.write_text(tpl.dumps(fresh), encoding="utf-8", newline="")
        elif path.exists():
            path.unlink()  # nothing but the builtin set left - the file has no reason to exist
        print(json.dumps({"saved": len(fresh), "file": str(path)}, ensure_ascii=False))
        return 0
    except (tpl.TemplateError, OSError, UnicodeError) as exc:
        # UnicodeError: a non-UTF-8 stdio pipe (Windows ANSI) - report, not a traceback.
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2


def _scaffold_parser() -> argparse.ArgumentParser:
    # The field kinds the help lists are the operations' own tables; _scaffold_main imports
    # the module before it parses anything, so the help costs no extra import.
    from xbsl import scaffold

    parser = i18n.ArgumentParser(
        prog="xbsl", description=i18n.t("cli.help.scaf.description")
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str) -> argparse.ArgumentParser:
        """One subcommand, its text serving as both the list entry and the description.

        `xbsl <command> --help` printed the arguments and nothing about the command itself,
        so a pointer to the tool that finishes the job (a field and the TEXTS of its
        translations are two commands) reached only the reader of the whole command list.
        """
        text = i18n.t(f"cli.help.scaf.{name}")
        return sub.add_parser(name, help=text, description=text)

    p = command("new-project")
    p.add_argument("root", help=i18n.t("cli.help.scaf.np-root"))
    p.add_argument("vendor", help=i18n.t("cli.help.scaf.np-vendor"))
    p.add_argument("name", help=i18n.t("cli.help.scaf.np-name"))
    p.add_argument("--representation", help=i18n.t("cli.help.scaf.np-representation"))
    p.add_argument("--version", default="1.0.0", help=i18n.t("cli.help.scaf.np-version"))
    p.add_argument("--compatibility", default="9.0", help=i18n.t("cli.help.scaf.np-compatibility"))
    p.add_argument("--subsystem", default="Основное", help=i18n.t("cli.help.scaf.np-subsystem"))
    p.add_argument("--library", action="store_true", help=i18n.t("cli.help.scaf.np-library"))

    p = command("new-object")
    p.add_argument("directory", help=i18n.t("cli.help.scaf.no-directory"))
    p.add_argument("kind", help=i18n.t("cli.help.scaf.no-kind"))
    p.add_argument("name", help=i18n.t("cli.help.scaf.no-name"))
    p.add_argument("--scope", help=i18n.t("cli.help.scaf.no-scope"))
    p.add_argument("--environment", help=i18n.t("cli.help.scaf.no-environment"))
    p.add_argument("--access", help=i18n.t("cli.help.scaf.no-access"))
    p.add_argument("--routes", help=i18n.t("cli.help.scaf.new-object-routes"))
    p.add_argument("--report", help=i18n.t("cli.help.scaf.new-object-report"))
    p.add_argument("--presentation", help=i18n.t("cli.help.scaf.no-presentation"))
    p.add_argument("--object-presentation",
                   help=i18n.t("cli.help.scaf.no-object-presentation"))
    p.add_argument("--record-presentation",
                   help=i18n.t("cli.help.scaf.no-record-presentation"))
    p.add_argument("--periodicity", help=i18n.t("cli.help.scaf.no-periodicity"))
    p.add_argument("--base", help=i18n.t("cli.help.scaf.no-base"))

    p = command("add-field")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.af-yaml"))
    # field_kind help lists the literal accepted kind names - the tool's words, each with its
    # English twin, not prose - taken from the operation itself, so the help names exactly what
    # it takes.
    p.add_argument("field_kind", help=scaffold.field_kinds_named(scaffold.ADD_FIELD_KINDS))
    p.add_argument("name", help=i18n.t("cli.help.scaf.af-name"))
    p.add_argument("--type", help=i18n.t("cli.help.scaf.af-type"))
    p.add_argument("--tabular", help=i18n.t("cli.help.scaf.add-field-tabular"))
    p.add_argument("--prop", action="append", metavar="КЛЮЧ=ЗНАЧЕНИЕ",
                   help=i18n.t("cli.help.scaf.field-prop"))
    p.add_argument("--doc", help=i18n.t("cli.help.scaf.af-doc"))

    p = command("set-field-property")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.sfp-yaml"))
    p.add_argument("field_kind", help=scaffold.field_kinds_named(scaffold.SET_PROPERTY_KINDS))
    p.add_argument("name", help=i18n.t("cli.help.scaf.sfp-name"))
    p.add_argument("--prop", action="append", required=True, metavar="КЛЮЧ=ЗНАЧЕНИЕ",
                   help=i18n.t("cli.help.scaf.field-prop"))
    p.add_argument("--tabular", help=i18n.t("cli.help.scaf.sfp-tabular"))

    p = command("add-route")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.ar-yaml"))
    p.add_argument("routes", help=i18n.t("cli.help.scaf.ar-routes"))

    p = command("add-localization")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.al-yaml"))
    p.add_argument("language", help=i18n.t("cli.help.scaf.al-language"))

    p = command("set-localization")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.al-yaml"))
    p.add_argument("name", nargs="?", help=i18n.t("cli.help.scaf.sl-name"))
    p.add_argument("--value", action="append", metavar="ЯЗЫК=ТЕКСТ",
                   help=i18n.t("cli.help.scaf.sl-value"))
    p.add_argument("--section", default="", help=i18n.t("cli.help.scaf.sl-section"))
    p.add_argument("--entries-file", metavar=i18n.t("cli.help.meta.file"),
                   help=i18n.t("cli.help.scaf.sl-entries-file"))
    p.add_argument("--entry", action="append", metavar="КЛЮЧ=JSON",
                   help=i18n.t("cli.help.scaf.sl-entry"))
    p.add_argument("--full-text", action="store_true",
                   help=i18n.t("cli.help.scaf.sl-full-text"))
    p.add_argument("--dry-run", action="store_true", help=i18n.t("cli.help.scaf.sl-dry-run"))

    p = command("localization-info")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.al-yaml"))

    p = command("add-method")
    p.add_argument("module_path", help=i18n.t("cli.help.scaf.am-module"))
    p.add_argument("name", help=i18n.t("cli.help.scaf.am-name"))
    p.add_argument("--params", default="", help=i18n.t("cli.help.scaf.add-method-params"))
    p.add_argument("--returns", help=i18n.t("cli.help.scaf.add-method-returns"))
    p.add_argument("--annotations", help=i18n.t("cli.help.scaf.add-method-annotations"))
    p.add_argument("--after", help=i18n.t("cli.help.scaf.add-method-after"))
    p.add_argument("--before", help=i18n.t("cli.help.scaf.add-method-before"))
    p.add_argument("--body", help=i18n.t("cli.help.scaf.add-method-body"))

    p = command("add-form")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("--name", help=i18n.t("cli.help.scaf.af2-name"))
    p.add_argument("--path", help=i18n.t("cli.help.scaf.yaml-vs-name"))
    p.add_argument("--forms", help=i18n.t("cli.help.scaf.add-form-forms"))
    p.add_argument("--card-min-width", type=int, help=i18n.t("cli.help.scaf.add-form-card-min-width"))
    p.add_argument("--card-placeholder", help=i18n.t("cli.help.scaf.add-form-card-placeholder"))
    p.add_argument("--overwrite", action="store_true", help=i18n.t("cli.help.scaf.af2-overwrite"))

    p = command("add-subsystem")
    p.add_argument("parent_dir", help=i18n.t("cli.help.scaf.as-parent"))
    p.add_argument("name", help=i18n.t("cli.help.scaf.as-name"))
    p.add_argument("--representation", help=i18n.t("cli.help.scaf.as-representation"))
    p.add_argument("--no-auto-interface", action="store_true", help=i18n.t("cli.help.scaf.as-no-auto-interface"))
    p.add_argument("--uses", help=i18n.t("cli.help.scaf.add-subsystem-uses"))

    p = command("add-dependency")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("vendor", help=i18n.t("cli.help.scaf.add-dependency-vendor"))
    p.add_argument("name", help=i18n.t("cli.help.scaf.add-dependency-name"))
    p.add_argument("version", help=i18n.t("cli.help.scaf.add-dependency-version"))
    p.add_argument("--path", help=i18n.t("cli.help.scaf.add-dependency-path"))

    p = command("rename-object")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("old_name", help=i18n.t("cli.help.scaf.ro-old"))
    p.add_argument("new_name", help=i18n.t("cli.help.scaf.ro-new"))
    p.add_argument("--new-presentation", help=i18n.t("cli.help.scaf.rename-new-presentation"))
    p.add_argument("--old-presentation", help=i18n.t("cli.help.scaf.rename-old-presentation"))
    p.add_argument("--path", help=i18n.t("cli.help.scaf.rename-path"))

    p = command("delete-object")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("--name", help=i18n.t("cli.help.scaf.arg.object-name"))
    p.add_argument("--path", help=i18n.t("cli.help.scaf.yaml-vs-name"))
    p.add_argument("--apply", action="store_true", help=i18n.t("cli.help.scaf.delete-apply"))

    p = command("move-object")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.mo-yaml"))
    p.add_argument("target_dir", help=i18n.t("cli.help.scaf.mo-target"))

    p = command("rename-package")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("package_dir", help=i18n.t("cli.help.scaf.rp-package"))
    p.add_argument("new_name", help=i18n.t("cli.help.scaf.rp-new"))

    p = command("move-resource")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("resource_path", help=i18n.t("cli.help.scaf.mr-path"))
    p.add_argument("target_dir", help=i18n.t("cli.help.scaf.mr-target"))

    p = command("rename-resource-folder")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("folder_dir", help=i18n.t("cli.help.scaf.rrf-folder"))
    p.add_argument("new_name", help=i18n.t("cli.help.scaf.rrf-new"))

    p = command("delete-resource-folder")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("folder_dir", help=i18n.t("cli.help.scaf.rrf-folder"))
    p.add_argument("--apply", action="store_true", help=i18n.t("cli.help.scaf.delete-apply"))

    p = command("set-access")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("--name", help=i18n.t("cli.help.scaf.arg.object-name"))
    p.add_argument("--path", help=i18n.t("cli.help.scaf.yaml-vs-name"))
    p.add_argument("--default", help=i18n.t("cli.help.scaf.set-access-default"))
    p.add_argument("--permission", action="append", metavar=i18n.t("cli.help.scaf.meta.right-method"),
                   help=i18n.t("cli.help.scaf.set-access-permission"))
    p.add_argument("--calc-by", help=i18n.t("cli.help.scaf.set-access-calc-by"))

    p = command("object-info")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("--name", help=i18n.t("cli.help.scaf.arg.object-name"))
    p.add_argument("--path", help=i18n.t("cli.help.scaf.yaml-vs-name"))

    p = command("resource-references")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("resource_path", help=i18n.t("cli.help.scaf.mr-path"))
    p.add_argument("--limit", type=int, default=100,
                   help=i18n.t("cli.help.scaf.resource-references-limit"))

    p = command("unused-resources")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("--include-protected", action="store_true",
                   help=i18n.t("cli.help.scaf.unused-resources-protected"))
    p.add_argument("--limit", type=int, default=100,
                   help=i18n.t("cli.help.scaf.unused-resources-limit"))

    p = command("project-info")
    p.add_argument("root", help=i18n.t("cli.help.scaf.arg.project-root"))
    p.add_argument("--kind", help=i18n.t("cli.help.scaf.project-info-kind"))
    p.add_argument("--subsystem", help=i18n.t("cli.help.scaf.project-info-subsystem"))
    p.add_argument("--package", help=i18n.t("cli.help.scaf.project-info-package"))
    p.add_argument("--project", help=i18n.t("cli.help.scaf.project-info-project"))
    p.add_argument("--brief", action="store_true",
                   help=i18n.t("cli.help.scaf.project-info-brief"))
    p.add_argument("--reference", action="store_true",
                   help=i18n.t("cli.help.scaf.project-info-reference"))

    p = command("form-tree")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.arg.form-yaml"))
    p.add_argument("--at", type=int, metavar=i18n.t("cli.help.scaf.meta.offset"),
                   help=i18n.t("cli.help.scaf.form-tree-at"))
    p.add_argument("--node", metavar=i18n.t("cli.help.scaf.meta.node-id"),
                   help=i18n.t("cli.help.scaf.form-tree-node"))
    p.add_argument("--name", metavar=i18n.t("cli.help.scaf.meta.name"),
                   help=i18n.t("cli.help.scaf.form-tree-name"))
    p.add_argument("--max-depth", type=int, default=0,
                   metavar=i18n.t("cli.help.scaf.meta.levels"),
                   help=i18n.t("cli.help.scaf.form-tree-max-depth"))
    p.add_argument("--no-properties", action="store_true",
                   help=i18n.t("cli.help.scaf.form-tree-no-properties"))
    p.add_argument("--brief", action="store_true",
                   help=i18n.t("cli.help.scaf.form-tree-brief"))

    p = command("form-edit")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.arg.form-yaml"))
    # A metavar instead of the choice list: sixteen values drown the usage line, so the
    # list goes into the description - the same shape as field_kind above.
    form_ops = ("insert", "insert-fragment", "move", "move-nodes",
                "remove", "remove-nodes", "wrap",
                "unwrap", "duplicate", "rename",
                "set-property", "reset-property",
                "property-add", "property-retype", "property-remove",
                "property-rename")
    p.add_argument("op", choices=form_ops, metavar=i18n.t("cli.help.scaf.meta.form-op"),
                   help=", ".join(form_ops))
    p.add_argument("--parent", help=i18n.t("cli.help.scaf.fe-parent"))
    p.add_argument("--slot", help=i18n.t("cli.help.scaf.fe-slot"))
    p.add_argument("--type", help=i18n.t("cli.help.scaf.fe-type"))
    p.add_argument("--name", help=i18n.t("cli.help.scaf.fe-name"))
    p.add_argument("--node", help=i18n.t("cli.help.scaf.fe-node"))
    p.add_argument("--nodes", action="append", metavar="ID[,ID...]",
                   help=i18n.t("cli.help.scaf.fe-nodes"))
    p.add_argument("--new-parent", help=i18n.t("cli.help.scaf.fe-new-parent"))
    p.add_argument("--container", help=i18n.t("cli.help.scaf.fe-container"))
    p.add_argument("--new-name", help=i18n.t("cli.help.scaf.fe-new-name"))
    p.add_argument("--before", help=i18n.t("cli.help.scaf.fe-before"))
    p.add_argument("--after", help=i18n.t("cli.help.scaf.fe-after"))
    p.add_argument("--key", help=i18n.t("cli.help.scaf.fe-key"))
    p.add_argument("--value", help=i18n.t("cli.help.scaf.fe-value"))
    p.add_argument("--value-yaml", help=i18n.t("cli.help.scaf.fe-value-yaml"))
    p.add_argument("--fragment", help=i18n.t("cli.help.scaf.fe-fragment"))
    p.add_argument("--fragment-file", metavar=i18n.t("cli.help.meta.file"),
                   help=i18n.t("cli.help.scaf.fe-fragment-file"))
    p.add_argument("--new-type", help=i18n.t("cli.help.scaf.fe-new-type"))

    p = command("form-handlers")
    p.add_argument("yaml_path", help=i18n.t("cli.help.scaf.arg.form-yaml"))
    p.add_argument("--node", help=i18n.t("cli.help.scaf.fh-node"))
    p.add_argument("--key", help=i18n.t("cli.help.scaf.fh-key"))
    p.add_argument("--method", help=i18n.t("cli.help.scaf.fh-method"))
    p.add_argument("--signature", help=i18n.t("cli.help.scaf.fh-signature"))

    for name, sp in sub.choices.items():
        # set-localization carries its own --dry-run above: a summary by key, not whole
        # files - the blanket help text below would misdescribe it.
        if name.endswith("-info") or name in (
            "form-tree", "resource-references", "unused-resources", "set-localization",
        ):
            continue
        sp.add_argument("--dry-run", action="store_true", help=i18n.t("cli.help.scaf.dry-run"))
    return parser


def _scaffold_lint(paths: list[str]) -> dict | None:
    """File-scope lint of the written files; without the Element data - None, not a failed operation."""
    from xbsl import dataset as _dataset
    from xbsl.engine import load, run_sources

    try:
        sources = [load(Path(p)) for p in paths if engine.is_source_file(Path(p))]
        diags = run_sources(sources, scopes=("file",))
        return report.report(diags, len(sources))
    except _dataset.DatasetError:
        return None


def _props(pairs: list[str] | None) -> dict[str, str] | None:
    """--prop КЛЮЧ=ЗНАЧЕНИЕ ... as a dict; the value may contain "=" (only the first splits)."""
    if not pairs:
        return None
    props: dict[str, str] = {}
    for item in pairs:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"Ожидается КЛЮЧ=ЗНАЧЕНИЕ, получено: '{item}'")
        props[key.strip()] = value
    return props


def _localization_entries_shape(entries: dict, source: str) -> dict:
    """Every key a word, every value a mapping of language to TEXT - or a plain refusal.

    One shape for both batch sources. A value that was not a string travelled on and got
    written through `str()`, so JSON `true` reached the row as the word "True"; a key that
    was not a string crashed the write inside `.strip()` instead of naming itself.
    """
    for key, values in entries.items():
        if not isinstance(key, str):
            raise ValueError(f"{source}: ключ {key!r} – не текст")
        if not isinstance(values, dict):
            raise ValueError(f"{source}: ключ {key}: ожидается объект вида "
                             '{"Язык": "Текст"}')
        for code, value in values.items():
            if not isinstance(code, str) or not isinstance(value, str):
                raise ValueError(
                    f"{source}: ключ {key}: значение языка {code} – не текст: {value!r}"
                )
    return entries


def _localization_entries_file(path: str) -> dict:
    """entries from a JSON or YAML file: a mapping of key -> values by language.

    YAML accepts valid JSON too (a JSON document IS a YAML document), so one loader reads
    either format without sniffing the extension.

    That loader leaves every scalar a string. The typed one judged the captions instead:
    `Yes` and `No` came back as booleans and went into the rows as "True" and "False",
    `12:30` as the sexagesimal number 750, and a key spelled `On` as the boolean True,
    which crashed the write. A file of localized captions carries text and nothing else.
    """
    import yaml as _yaml

    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError(f"{path}: файл не прочитан: {exc}") from exc
    try:
        data = _yaml.load(text, Loader=_yaml.BaseLoader)
    except _yaml.YAMLError as exc:
        raise ValueError(f"{path}: JSON/YAML не разобран: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидается отображение ключ -> значения по языкам")
    return _localization_entries_shape(data, path)


def _localization_entry_flags(items: list[str] | None) -> dict:
    """entries from repeated --entry КЛЮЧ=JSON flags - a batch without a file for a few keys."""
    out: dict = {}
    for item in items or []:
        key, sep, payload = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f"Ожидается КЛЮЧ=JSON, получено: '{item}'")
        try:
            values = json.loads(payload)
        except ValueError as exc:
            raise ValueError(f"--entry {key}: JSON не разобран: {exc}") from exc
        if not isinstance(values, dict):
            raise ValueError(f"--entry {key}: ожидается объект вида " '{"Язык": "Текст"}')
        if key in out:
            raise ValueError(f"Ключ {key} назван в --entry более одного раза")
        out[key] = values
    return _localization_entries_shape(out, "--entry")


def _merged_localization_entries(args) -> dict:
    """entries from every source set-localization accepts, refusing a key named twice.

    One key on the command line (`name` + `--value`) composes with a batch (`--entries-file`
    and/or repeated `--entry`) rather than excluding it - a caller adding one more string to
    an otherwise file-driven batch does not need a second run for it. A key named by more
    than one source is refused instead of letting the last one silently win.
    """
    sources: list[tuple[str, dict]] = []
    if args.name is None and args.value:
        # --value describes the key named on the command line. Beside a batch and without
        # that key it was simply dropped, and the caller read a successful answer about the
        # keys of the batch as if their values had been taken too.
        raise ValueError(
            "--value относится к ключу (name): назовите ключ или пишите --entry КЛЮЧ=JSON"
        )
    if args.name is not None:
        sources.append(("name", {args.name: _props(args.value) or {}}))
    if args.entries_file:
        sources.append(("--entries-file", _localization_entries_file(args.entries_file)))
    if args.entry:
        sources.append(("--entry", _localization_entry_flags(args.entry)))
    if not sources:
        raise ValueError("Укажите ключ (name) или пакет: --entries-file/--entry")
    merged: dict = {}
    for label, entries in sources:
        for key, values in entries.items():
            if key in merged:
                raise ValueError(f"Ключ {key} назван более одного раза (в {label})")
            merged[key] = values
    return merged


def _set_localization_summary(entries) -> list[dict]:
    return [
        {"key": e.key, "language": e.language, "file": str(e.file), "old": e.old, "new": e.new}
        for e in entries
    ]


def _set_localization_main(args) -> int:
    """`set-localization`: one key or a batch, a --dry-run summary instead of whole files.

    A single set-localization call used to print BOTH translated files whole to report a
    one-line change - 103 KB for one key on a project with two languages. The summary here
    carries exactly what changed (key, language, file, before, after); --full-text asks for
    the files back, the way it used to answer, for the rare caller that needs the whole text
    rather than the row.
    """
    from xbsl import scaffold

    if args.full_text and not args.dry_run:
        raise ValueError("--full-text нужен вместе с --dry-run")
    entries = _merged_localization_entries(args)
    outcome = scaffold.op_set_localization_batch(
        Path(args.yaml_path), entries, section=args.section,
    )
    summary = _set_localization_summary(outcome.entries)
    if args.dry_run:
        payload = {"summary": summary, "notes": outcome.result.notes, "dry-run": True}
        if args.full_text:
            payload["files"] = outcome.result.as_dict()["files"]
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    written = scaffold.apply_result(outcome.result)
    print(json.dumps({
        "summary": summary,
        # The same keys every other scaffold write answers with: a client reading `renames`
        # from one subcommand and not from this one has to special-case exactly this call.
        "renames": [
            {"from": str(r.old_path), "to": str(r.new_path)} for r in outcome.result.renames
        ],
        "files": [{"path": str(c.path), "created": c.created} for c in outcome.result.changes],
        "notes": outcome.result.notes,
        "lint": _scaffold_lint(written),
    }, ensure_ascii=False))
    return 0


def _scaffold_main(argv: list[str]) -> int:
    from xbsl import scaffold

    args = _scaffold_parser().parse_args(argv)
    try:
        if args.command == "new-project":
            result = scaffold.op_new_project(
                Path(args.root), args.vendor, args.name,
                representation=args.representation, version=args.version,
                compatibility=args.compatibility, subsystem=args.subsystem,
                library=args.library,
            )
        elif args.command == "new-object":
            result = scaffold.op_new_object(
                Path(args.directory), args.kind, args.name,
                scope=args.scope, environment=args.environment, access=args.access,
                routes=args.routes, presentation=args.presentation, base=args.base,
                report=json.loads(args.report) if args.report else None,
                object_presentation=args.object_presentation,
                record_presentation=args.record_presentation,
                periodicity=args.periodicity,
            )
        elif args.command == "add-field":
            result = scaffold.op_add_field(
                Path(args.yaml_path), args.field_kind, args.name,
                type_=args.type, tabular=args.tabular, props=_props(args.prop), doc=args.doc,
            )
        elif args.command == "set-field-property":
            result = scaffold.op_set_field_property(
                Path(args.yaml_path), args.field_kind, args.name, _props(args.prop),
                tabular=args.tabular,
            )
        elif args.command == "add-route":
            result = scaffold.op_add_route(Path(args.yaml_path), args.routes)
        elif args.command == "add-localization":
            result = scaffold.op_add_localization(Path(args.yaml_path), args.language)
        elif args.command == "set-localization":
            return _set_localization_main(args)
        elif args.command == "localization-info":
            print(json.dumps(
                scaffold.localization_info(Path(args.yaml_path)), ensure_ascii=False,
            ))
            return 0
        elif args.command == "add-method":
            result = scaffold.op_add_method(
                Path(args.module_path), args.name,
                params=args.params, returns=args.returns,
                annotations=args.annotations, after=args.after, before=args.before,
                body=args.body,
            )
        elif args.command == "add-form":
            result = scaffold.op_add_form(
                Path(args.root), name=args.name,
                yaml_path=Path(args.path) if args.path else None,
                forms=args.forms.split(",") if args.forms else None,
                overwrite=args.overwrite,
                card_min_width=args.card_min_width,
                card_placeholder=args.card_placeholder,
            )
        elif args.command == "add-subsystem":
            result = scaffold.op_add_subsystem(
                Path(args.parent_dir), args.name,
                representation=args.representation,
                auto_interface=not args.no_auto_interface,
                uses=args.uses.split(",") if args.uses else None,
            )
        elif args.command == "add-dependency":
            result = scaffold.op_add_dependency(
                Path(args.root), args.vendor, args.name, args.version,
                project_yaml=Path(args.path) if args.path else None,
            )
        elif args.command == "set-access":
            perms = {}
            for item in args.permission or []:
                right, sep, method = item.partition("=")
                if not sep:
                    raise ValueError(f"Ожидается ПРАВО=СПОСОБ, получено: '{item}'")
                perms[right.strip()] = method.strip()
            result = scaffold.op_set_access(
                Path(args.root), name=args.name,
                yaml_path=Path(args.path) if args.path else None,
                default=args.default, permissions=perms or None,
                calc_by=[f.strip() for f in args.calc_by.split(",")] if args.calc_by else None,
            )
        elif args.command == "rename-object":
            result = scaffold.op_rename_object(
                Path(args.root), args.old_name, args.new_name,
                new_presentation=args.new_presentation,
                old_presentation=args.old_presentation,
                yaml_path=Path(args.path) if args.path else None,
            )
        elif args.command == "delete-object":
            result = scaffold.op_delete_object(
                Path(args.root), args.name,
                yaml_path=Path(args.path) if args.path else None,
            )
            # Deletion is irreversible: the PLAN is the default answer, --apply performs it.
            if not args.apply or args.dry_run:
                payload = result.as_dict(content=False)
                payload["dry-run"] = True
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            scaffold.apply_result(result)
            print(json.dumps(result.as_dict(content=False), ensure_ascii=False))
            return 0
        elif args.command == "move-object":
            result = scaffold.op_move_object(
                Path(args.root), Path(args.yaml_path), Path(args.target_dir),
            )
        elif args.command == "rename-package":
            result = scaffold.op_rename_package(
                Path(args.root), Path(args.package_dir), args.new_name,
            )
        elif args.command == "move-resource":
            result = scaffold.op_move_resource(
                Path(args.root), Path(args.resource_path), Path(args.target_dir),
            )
        elif args.command == "rename-resource-folder":
            result = scaffold.op_rename_resource_folder(
                Path(args.root), Path(args.folder_dir), args.new_name,
            )
        elif args.command == "delete-resource-folder":
            result = scaffold.op_delete_resource_folder(Path(args.root), Path(args.folder_dir))
            # Irreversible, like delete-object: the PLAN is the default answer, --apply performs it.
            if not args.apply or args.dry_run:
                payload = result.as_dict(content=False)
                payload["dry-run"] = True
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            scaffold.apply_result(result)
            print(json.dumps(result.as_dict(content=False), ensure_ascii=False))
            return 0
        elif args.command == "form-tree":
            from xbsl import formedits, formmodel

            form = formedits.load_form(Path(args.yaml_path))
            if args.at is not None:
                node = formmodel.node_at(form, args.at)
                payload = {"node": formmodel.node_dict(node, deep=False) if node else None}
                if node is not None:
                    # Parity with LSP xbsl/formNodeAt: the nearest parent COMPONENT
                    # (slots skipped) without children, null for the root.
                    parent = formmodel.parent_component(form, node)
                    payload["parent"] = (
                        formmodel.node_dict(parent, deep=False) if parent else None
                    )
            else:
                if args.node and args.name:
                    raise ValueError("Укажите только один из флагов --node и --name")
                depth = args.max_depth if args.max_depth and args.max_depth > 0 else None
                shape = {"max_depth": depth, "properties": not args.no_properties}

                def as_dict(node):
                    if args.brief:
                        return formmodel.node_skeleton(node, max_depth=depth)
                    return formmodel.node_dict(node, **shape)

                if args.name:
                    found = formmodel.find_by_name(form.root, args.name)
                    if not found:
                        raise ValueError(
                            f"Компонент с именем \"{args.name}\" в форме не найден"
                        )
                    payload = {"roots": [as_dict(n) for n in found]}
                elif args.node:
                    node = formmodel.get_node(form, args.node)
                    payload = {"root": as_dict(node)}
                else:
                    # The whole form carries the records of its own `Properties` section, as
                    # meta_component_tree and xbsl/formTree answer it: they belong to the
                    # element, not to a node.
                    payload = {"root": as_dict(form.root),
                               "componentProperties": formmodel.component_properties_dicts(form)}
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        elif args.command == "form-edit":
            from xbsl import formedits

            fragment = args.fragment
            if args.fragment_file:
                if fragment is not None:
                    raise ValueError("Укажите только один из флагов --fragment и --fragment-file")
                fragment = Path(args.fragment_file).read_text(encoding="utf-8-sig")
            outcome = formedits.op_component_edit(Path(args.yaml_path), args.op, {
                "parent": args.parent, "slot": args.slot, "type": args.type,
                "name": args.name, "node": args.node, "nodes": args.nodes,
                "new_parent": args.new_parent,
                "container": args.container, "new_name": args.new_name,
                "before": args.before, "after": args.after,
                "key": args.key, "value": args.value, "value_yaml": args.value_yaml,
                "fragment": fragment, "new_type": args.new_type,
            })
            if args.dry_run:
                payload = outcome.result.as_dict()
                payload["edits"] = [
                    {"start": e.start, "end": e.end, "newText": e.new_text}
                    for e in outcome.edits
                ]
                payload["node"] = outcome.node
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            written = scaffold.apply_result(outcome.result)
            out = {
                "files": [
                    {"path": str(c.path), "created": c.created}
                    for c in outcome.result.changes
                ],
                "notes": outcome.result.notes,
                "node": outcome.node,
                "lint": _scaffold_lint(written),
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0
        elif args.command == "form-handlers":
            from xbsl import formhandlers

            if not args.node and not args.key:
                # The list mode: the methods of the paired module (the same shape as
                # the LSP xbsl/moduleHandlers, with a path instead of a uri).
                module_path = formhandlers.module_path_for(Path(args.yaml_path))
                if module_path.is_file():
                    from xbsl.engine import load

                    methods, errors = formhandlers.module_methods(load(module_path).text)
                    payload = {"available": True, "module": str(module_path),
                               "methods": methods, "parseErrors": errors}
                else:
                    payload = {"available": False, "module": None, "methods": []}
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            if not (args.node and args.key):
                raise ValueError("Для создания обработчика нужны оба флага --node и --key")
            outcome = formhandlers.op_add_handler(
                Path(args.yaml_path), args.node, args.key,
                method=args.method, signature=args.signature,
            )
            extras = {
                "method": outcome.plan.method,
                "created": outcome.plan.created,
                "methodAdded": outcome.plan.method_added,
            }
            if args.dry_run:
                payload = outcome.result.as_dict()
                payload.update(extras)
                print(json.dumps(payload, ensure_ascii=False))
                return 0
            written = scaffold.apply_result(outcome.result)
            out = {
                "files": [
                    {"path": str(c.path), "created": c.created}
                    for c in outcome.result.changes
                ],
                "notes": outcome.result.notes,
                **extras,
                "lint": _scaffold_lint(written),
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0
        elif args.command == "object-info":
            print(json.dumps(
                scaffold.object_info(
                    Path(args.root), name=args.name,
                    yaml_path=Path(args.path) if args.path else None,
                ),
                ensure_ascii=False,
            ))
            return 0
        elif args.command == "resource-references":
            answer = scaffold.resource_references(Path(args.root), Path(args.resource_path),
                                                  limit=args.limit)
            print(json.dumps(answer, ensure_ascii=False))
            if answer["hasMore"]:
                # stdout stays one JSON document for a reader that parses it; the person at
                # the terminal learns from stderr that the list is not all of the places.
                print(i18n.t("cli.resource-references-more", shown=len(answer["references"]),
                             total=answer["total"]), file=sys.stderr)
            return 0
        elif args.command == "unused-resources":
            from xbsl import resource_usage

            print(json.dumps(
                resource_usage.compact(
                    resource_usage.analyze(Path(args.root)),
                    include_protected=args.include_protected,
                    limit=args.limit,
                ),
                ensure_ascii=False,
            ))
            return 0
        else:  # project-info
            print(json.dumps(
                scaffold.project_info(Path(args.root), kind=args.kind,
                                      subsystem=args.subsystem, brief=args.brief,
                                      package=args.package, project=args.project,
                                      reference=args.reference),
                ensure_ascii=False,
            ))
            return 0
    except (scaffold.ScaffoldError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2

    if args.dry_run:
        print(json.dumps(result.as_dict(), ensure_ascii=False))
        return 0
    written = scaffold.apply_result(result)
    out = {
        "renames": [
            {"from": str(r.old_path), "to": str(r.new_path)} for r in result.renames
        ],
        "files": [{"path": str(c.path), "created": c.created} for c in result.changes],
        "notes": result.notes + result.details,
        "lint": _scaffold_lint(written),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _refuse_lint_input(message: str, args) -> int:
    if args.format == "json":
        _emit_report(json.dumps({"error": message}, ensure_ascii=False), args.out)
    else:
        print(message, file=sys.stderr)
    return 2


def _refuse_ci(exc: cijob.CiLintError, args) -> int:
    """The refusal of `--as-ci`: the reason on stderr, and in the json report as well."""
    print(str(exc), file=sys.stderr)
    if args.format == "json":
        # A refusal is where a machine reader needs the reason most, and stderr is not where
        # it looks. The payload carries no `diagnostics` on purpose: the run never happened,
        # and an empty list of findings reads like a clean tree.
        _emit_report(json.dumps(
            {"error": str(exc), "summary": {"as_ci": cijob.refused(str(exc))}},
            ensure_ascii=False,
        ), args.out)
    return 2


def _describe_job(job: cijob.CiLint, args) -> None:
    """The job a text run adopted, said on stderr before its findings."""
    print(job.describe(), file=sys.stderr)
    # A pipeline that runs the linter twice checks two different trees by two different sets,
    # and a run that took one of them without being asked must not let the reader believe
    # there was only one.
    if not args.as_ci_job and job.hint():
        print(job.hint(), file=sys.stderr)
    # Said whatever job was asked for: a pipeline whose jobs come from a template nobody
    # fetched has a blind spot, and only the reader knows if it matters.
    if job.note():
        print(job.note(), file=sys.stderr)


@dataclass
class _PartCheck:
    """One project root of a check-mode run: what it ran by and what it found.

    The baseline fields are filled by _judge_by_baseline; `suppressed` stays None for a root
    no baseline judged.
    """

    part: ProjectPart
    job: cijob.CiLint | None
    settings: CheckSettings
    active: list
    diagnostics: list
    fix: dict = field(default_factory=dict)
    accepted: list | None = None
    baseline: Path | None = None
    found: bool = False
    suppressed: int | None = None
    unused: int = 0
    stale: list = field(default_factory=list)
    not_checked: list = field(default_factory=list)
    reworded: list = field(default_factory=list)


def _check_part(part: ProjectPart, job: cijob.CiLint | None, settings: CheckSettings,
                args) -> _PartCheck:
    """Check one project root by its settings: the findings before the baseline."""
    from xbsl.engine import active_rules, run_parallel
    from xbsl.rules import comment_names

    select, ignore, enable = (_parse_set(settings.select), _parse_set(settings.ignore),
                              _parse_set(settings.enable))
    check = _PartCheck(part, job, settings, active_rules(select, ignore, enable), [])
    with comment_names.other_systems(_parse_systems(settings.systems)):
        if args.fix:
            from xbsl import fixer

            target = Path(settings.baseline) if settings.baseline else None
            if target is None and not settings.no_baseline:
                target = baseline.discover(part.counted)
            check.diagnostics, check.fix, check.accepted = fixer.fix_paths(
                part.files, select=select, ignore=ignore, enable=enable,
                requested=part.requested, baseline_path=target,
            )
        else:
            check.diagnostics = _filter_requested(
                run_parallel(
                    part.files, select=select, ignore=ignore, enable=enable,
                    jobs=args.jobs, element_version=args.element_version or None,
                    context=_context_of(part.files, part.requested),
                ),
                part.requested,
            )
    return check


def _judge_by_baseline(check: _PartCheck, reach: dict[Path, list[Path]], nested: list[Path],
                       args) -> None:
    """Pass the findings of one root through its baseline; with --prune-baseline, prune it.

    The file is read here, one root after another: two roots of one checkout share a
    baseline, and the second one must read what the pruning of the first one left.
    """
    target = check.baseline
    data = baseline.load(target)
    # The rule set the run carried and the paths it reached: an entry of a rule nobody ran, or
    # of a file nobody asked about, is not stale debt - it is debt nobody looked at, and
    # pruning it would drop the record silently.
    carried = {rule.id for rule in check.active}
    roots = baseline.roots_of([Path(p) for p in check.part.asked], target.parent)
    check.diagnostics, check.suppressed, check.unused, check.stale = baseline.apply(
        check.diagnostics, data, target.parent, carried, roots,
        accepted=check.accepted if args.fix else None, reworded=check.reworded,
    )
    check.stale, allowed = without_nested(check.stale, target.parent, nested)
    check.unused -= allowed
    joint = baseline.roots_of(reach.get(target.resolve(), []), target.parent)
    check.not_checked = baseline.not_checked_entries(data, carried, joint)
    # The stale entries are named, not just counted: without the list the only way to find
    # them was to rewrite the whole baseline and diff it.
    if (args.stale_baseline or args.prune_baseline) and args.format == "text":
        for entry in check.stale:
            print(i18n.t(
                "cli.baseline-stale-entry", path=entry["path"], rule=entry["rule"],
                count=entry["count"], message=entry["message"],
            ), file=sys.stderr)
            # The reason is prose a human wrote about a deliberate exclusion, not a counter
            # the tool keeps - it is read out before the entry goes.
            if entry.get("reason"):
                print(i18n.t("cli.baseline-stale-reason", reason=entry["reason"]),
                      file=sys.stderr)
    if args.prune_baseline:
        if check.stale:
            baseline.save(target, baseline.without_entries(data, check.stale))
        print(i18n.t("cli.baseline-pruned", path=target, removed=len(check.stale)),
              file=sys.stderr)
        # Removing a reasoned entry removes the sentence with it: the file is under version
        # control, and after the commit that text is only in the history.
        reasoned = sum(1 for entry in check.stale if entry.get("reason"))
        if reasoned:
            print(i18n.t("cli.baseline-pruned-reasons", count=reasoned), file=sys.stderr)


def _baseline_record(check: _PartCheck) -> dict:
    """The json keys that tell what the baseline of one root took."""
    record = {
        "baselined": check.suppressed,
        # Two different units, both useful: `unused` counts the suppressions nobody spent,
        # `stale` the entries they belong to (one entry may allow several).
        "baseline_unused": check.unused,
        "baseline_stale": len(check.stale),
        "baseline_stale_entries": check.stale,
        # Entries the run could not judge: their rule was not in the selection. Named apart
        # so two environments with different rule sets stop contradicting each other about
        # one and the same baseline.
        "baseline_not_checked": len(check.not_checked),
    }
    split = baseline.not_checked_split(check.not_checked)
    record["baseline_not_checked_rules"] = split["rules"]
    record["baseline_not_checked_paths"] = split["paths"]
    # Entries frozen under an earlier wording of their rule: they hold their findings, and a
    # rewrite brings their text up to date.
    if check.reworded:
        record["baseline_reworded"] = len(check.reworded)
        record["baseline_reworded_entries"] = check.reworded
    return record


def _part_record(check: _PartCheck, args) -> dict:
    """The entry of one root in `summary.projects`: its counts, its job and its baseline."""
    record = report.project_record(check.part.root, check.diagnostics,
                                   len(check.part.counted))
    record.update(check.fix)
    if check.job is not None:
        record["as_ci"] = check.job.as_dict(hint=not args.as_ci_job)
    if check.suppressed is not None:
        record["baseline"] = str(check.baseline)
        record.update(_baseline_record(check))
    return record


def _part_line(check: _PartCheck) -> str:
    """The line of one root under the totals of a text run."""
    root = (str(check.part.root) if check.part.root is not None
            else i18n.t("cli.project-outside"))
    errors = sum(1 for d in check.diagnostics if d.severity.value == "error")
    line = i18n.t("cli.project-line", root=root, files=len(check.part.counted),
                  diags=len(check.diagnostics), errors=errors)
    if check.suppressed is not None:
        line += i18n.t("cli.project-baselined", path=check.baseline, count=check.suppressed)
    return line


def _compact_text_lines(diagnostics: list) -> list[str]:
    """Short text report for `xbsl --compact`: errors whole, short list or per-rule counts.

    Mirrors report.compact(): info findings are counted rather than listed; up to
    COMPACT_FINDINGS_LIMIT non-info findings are printed one per line, and past that limit
    every error is printed in full followed by the per-rule table and a short hint.
    """
    ordered = sorted(diagnostics, key=lambda x: x.sort_key())
    info = [d for d in ordered if d.severity.value == "info"]
    shown = [d for d in ordered if d.severity.value != "info"]
    errors = [d for d in shown if d.severity.value == "error"]
    lines: list[str] = []
    if len(shown) <= report.COMPACT_FINDINGS_LIMIT:
        lines.extend(d.format() for d in shown)
    else:
        if errors:
            lines.extend(d.format() for d in errors)
            lines.append("")
        lines.extend(rundiff.rule_table_lines(ordered))
        lines.append(i18n.t(
            "cli.compact-findings-hint", count=len(shown), limit=report.COMPACT_FINDINGS_LIMIT,
        ))
    if info:
        lines.append(i18n.t(
            "cli.compact-info-hint", count=len(info),
            rules=report.tally([report.diag_dict(d) for d in info]),
        ))
    return lines


def _brief_report(args, diagnostics, checked: int, active, selection: dict,
                  saved: rundiff.Run | None, suppressed: int | None) -> int:
    """The report of `--summary` and `--compare`: the counts by rule, or what changed.

    The run is saved before anything is printed: a line saying it was saved must not come
    out of a run whose file could not be written. The rule set goes to stderr as in the
    text report, so a comparison of two engines names the one that answered.
    """
    if args.compare is None:
        lines = rundiff.summary_lines(diagnostics, checked=checked, suppressed=suppressed)
    else:
        from xbsl.engine import RULES

        carried = {rule.id for rule in active}
        run = rundiff.record(
            diagnostics, args.paths or ["."], checked=checked, lang=i18n.current_lang(),
            selection=selection, rules={rule.id: rule.id in carried for rule in RULES},
            engine=__version__,
        )
        changes = rundiff.compare(saved, run) if saved is not None else None
        try:
            rundiff.save(Path(args.compare), run, changes)
        except OSError as exc:
            print(i18n.t("rundiff.save-failed", path=args.compare, error=exc), file=sys.stderr)
            return 2
        if changes is None:
            lines = rundiff.summary_lines(diagnostics, checked=checked, suppressed=suppressed)
            lines.append(i18n.t("rundiff.first", path=args.compare))
        else:
            lines = rundiff.changes_lines(changes, diagnostics, path=args.compare,
                                          checked=checked, suppressed=suppressed)
    _emit_report("\n".join(lines), args.out)
    print(environment.provenance_note(environment.provenance(active)), file=sys.stderr)
    return 0


def _check_main(argv: list[str]) -> int:
    """The check mode: `xbsl <paths> [options]`, also spelled `xbsl lint <paths>`."""
    # The language must be known BEFORE build_parser: the check-mode help (help=) is assembled in
    # the chosen language. Prescan argv for --lang; env and locale are read by t() via current_lang().
    i18n.set_lang(i18n.lang_from_argv(argv))
    parser = build_parser()
    args = parser.parse_args(argv)

    # Re-pin from the parsed value: argparse also accepts an abbreviation (--lan en) that the
    # prescan does not catch; for the runtime this is the authoritative source.
    i18n.set_lang(args.lang)  # None keeps the env/locale lookup order
    if args.data_dir:
        dataset.set_data_root(args.data_dir)
    if args.element_version:
        dataset.set_version(args.element_version)

    if args.rules_filter.strip() and not args.list_rules:
        # The flag narrows a listing and nothing else. On a checking run it did nothing at
        # all, while the run read as if its rule set had been narrowed by it.
        print(i18n.t("cli.rules-filter-needs-list"), file=sys.stderr)
        return 2

    if args.where:
        # The engine first, then the data it reads: a data root says little until it is
        # known which copy of the engine - and under which interpreter - resolved it.
        print(i18n.t("cli.where.location", path=environment.location()))
        print(i18n.t("cli.where.python", path=sys.executable))
        print(f"корень данных: {dataset.data_root()}")
        print(f"источник: {dataset.data_root_source()}")
        try:
            print(f"версия по умолчанию: {dataset.default_version()}")
            avail = dataset.available_versions()
            print(f"доступные версии: {', '.join(avail) if avail else '–'}")
        except dataset.DatasetError as exc:
            print(f"индекс версий: {exc}")
        return 0

    try:
        dataset.resolve_version()  # check the selected data version is available
    except dataset.DatasetError as exc:
        print(i18n.t("cli.data-error", error=exc), file=sys.stderr)
        return 2

    if args.index:
        # Index mode: a JSON dump of the project for editor navigation, nothing on stderr.
        # The lexer (and the member families) needs the Element data, checked above.
        from xbsl.indexer import build_index

        if len(args.paths) != 1:
            print(i18n.t("cli.index-single-path"), file=sys.stderr)
            return 2
        root = Path(args.paths[0])
        if not root.exists():
            print(i18n.t("cli.index-missing-path", path=args.paths[0]), file=sys.stderr)
            return 2
        print(json.dumps(build_index(root), ensure_ascii=False))
        return 0

    from xbsl.engine import (
        RULES, active_rules, load, make_source, matching_rules, near_rule_groups, run_sources,
        unknown_selectors,
    )
    from xbsl.rules import comment_names

    # The caller's own settings, before a CI job adds to them: in a run over several project
    # roots every root takes the job of its own checkout on top of these.
    own = CheckSettings(args.select, args.ignore, args.enable, args.other_system,
                        args.baseline, args.no_baseline)
    unknown = unknown_selectors(_parse_set(own.select))
    if unknown and not args.list_rules:
        return _refuse_lint_input(i18n.t("cli.unknown-selectors", selectors=", ".join(unknown)), args)
    adopted: cijob.CiLint | None = None
    if args.as_ci is not None or args.as_ci_job:
        # "As in CI" is read from the pipeline file itself, never from a second list of rules
        # kept in step by hand: the job's --enable flags are what a local pass was missing,
        # and a mismatch is then impossible by construction.
        try:
            job = cijob.find(args.paths, args.as_ci or None, args.as_ci_job)
        except cijob.CiLintError as exc:
            return _refuse_ci(exc, args)
        unknown = unknown_selectors(set(job.select))
        if unknown and not args.list_rules:
            return _refuse_ci(cijob.CiLintError(
                i18n.t("cli.unknown-selectors", selectors=", ".join(unknown)),
            ), args)
        adopted = job
        merged = own.with_job(job)
        args.select, args.ignore, args.enable = merged.select, merged.ignore, merged.enable
        args.other_system = merged.systems
        args.baseline, args.no_baseline = merged.baseline, merged.no_baseline
        if args.format == "text":
            _describe_job(job, args)

    select = _parse_set(args.select)
    ignore = _parse_set(args.ignore)
    enable = _parse_set(args.enable)
    comment_names.set_other_systems(_parse_systems(args.other_system))

    if args.list_rules:
        # Narrowed the way a run is: `--list-rules --select code/duplicate-method-body`
        # answers about one rule (an id, a group or a tier letter) instead of making the
        # reader carry the whole registry to find one line.
        listed = active_rules(select, ignore, enable) if select or ignore else list(RULES)
        narrowed = matching_rules(listed, args.rules_filter)
        if args.rules_filter.strip() and not narrowed:
            # A filter that names nothing is likely a typo, not an empty registry - the
            # groups closest to it by spelling are the fastest way back to a real one.
            groups = near_rule_groups(listed, args.rules_filter)
            key = "cli.no-rules-filter" if groups else "cli.no-rules-filter-none"
            message = i18n.t(key, filter=args.rules_filter, groups=", ".join(groups))
            if args.format == "json":
                _emit_report(json.dumps(
                    {"error": message, "near_groups": groups}, ensure_ascii=False,
                ), args.out)
            else:
                print(message)
            return 0
        listed = narrowed
        if args.format == "json":
            # The same records the MCP `list_rules` answers with: a client that needs the
            # parameters of a rule reads them instead of parsing the prose below, whose
            # continuation lines are language-dependent and were simply dropped.
            _emit_report(json.dumps(
                [r.as_dict() for r in sorted(listed, key=lambda x: (x.tier, x.id))],
                ensure_ascii=False,
            ), args.out)
            return 0
        for r in sorted(listed, key=lambda x: (x.tier, x.id)):
            mark = "   " if r.enabled_by_default else "off"
            print(f"{r.tier} {mark} {r.id:30} {r.severity.value:7} {r.title}")
            # A bare "off" leaves the reader guessing whether the rule is broken, noisy or
            # simply not for them - so a disabled rule states its reason right here.
            if r.off_reason_text:
                print(f"       {i18n.t('cli.rule-off')}: {r.off_reason_text}")
            # The value the rule judges by, said out loud: it used to be a constant in the
            # sources, and the only way to learn it was to rewrite the code around a guess
            # and re-run the linter over the whole project.
            for p in r.params:
                print("       " + i18n.t(
                    "cli.rule-param", name=p.name, value=p.value, default=p.default,
                    env=p.env, doc=p.doc,
                ))
        if not listed:
            # An empty answer to a selection is a mistyped key, not an empty registry -
            # the two used to read the same, and "no rules registered yet" sent the reader
            # looking for a broken installation.
            keys = sorted((select or set()) | (ignore or set()) | (enable or set()))
            print(i18n.t("cli.no-rules-selected", keys=", ".join(keys), total=len(RULES))
                  if RULES else i18n.t("cli.no-rules"))
        return 0
    # The rule set of this run, named in every report: two installations answering
    # differently about one tree differ here first, and the report must say so itself.
    active = active_rules(select, ignore, enable)

    changed = None
    if args.since is not None:
        if args.stdin:
            return _refuse_lint_input(i18n.t("cli.since-needs-files"), args)
        conflict = next((flag for flag, enabled in (
            ("--fix", args.fix), ("--compare", args.compare is not None),
            ("--write-baseline", args.write_baseline), ("--prune-baseline", args.prune_baseline),
        ) if enabled), None)
        if conflict:
            return _refuse_lint_input(i18n.t("cli.since-conflict", flag=conflict), args)
        try:
            changed = lint_scope.changed_paths(args.paths or ["."], args.since)
        except ValueError as exc:
            return _refuse_lint_input(str(exc), args)

    if args.fix and args.stdin:
        print(i18n.t("cli.fix-needs-files"), file=sys.stderr)
        return 2
    if args.fix and (args.write_baseline or args.prune_baseline):
        print(i18n.t("cli.fix-conflicts-baseline"), file=sys.stderr)
        return 2

    # The counts and the comparison are a text report of their own. Beside a second report
    # one of the two would go unprinted, and a comparison that is not saved leaves the next
    # run nothing to compare with.
    brief = args.summary or args.compare is not None
    clash = (f"--format {args.format}" if args.format != "text"
             else "--write-baseline" if args.write_baseline else None)
    if brief and clash:
        print(i18n.t("cli.summary-conflict", flag=clash), file=sys.stderr)
        return 2
    if args.compact and args.format == "codeclimate":
        print(i18n.t("cli.compact-conflict", flag="--format codeclimate"), file=sys.stderr)
        return 2
    saved: rundiff.Run | None = None
    if args.compare is not None:
        # Read before the run: a file that cannot be compared with is refused before minutes
        # of checking go into a result with nowhere to go.
        try:
            saved = rundiff.load(Path(args.compare), i18n.current_lang())
        except rundiff.RunStateError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    settings = CheckSettings(args.select, args.ignore, args.enable, args.other_system,
                             args.baseline, args.no_baseline)
    if args.stdin:
        # Editor mode: one buffer from stdin, checked with per-file rules only (cross-file rules
        # need the whole project). --filename sets the kind (.xbsl/.yaml) and the reported path.
        if not args.filename:
            print(i18n.t("cli.stdin-needs-filename"), file=sys.stderr)
            return 2
        src = make_source(Path(args.filename), sys.stdin.buffer.read())
        buffer = ProjectPart(None, [args.filename], [Path(args.filename)], None)
        checks = [_PartCheck(buffer, adopted, settings, active, run_sources(
            [src], select=select, ignore=ignore, enable=enable, scopes=("file",),
        ))]
    else:
        # A path that does not exist is a mistake, not an empty check: `xbsl e1c/sit` used to
        # answer "0 files checked, 0 findings" with the exit code of a clean run, so a typo in
        # a CI step passed for a green check of the whole project. The same shape covers a
        # mistyped subcommand - an unknown name is parsed as a path (`list-rules` against
        # `--list-rules`).
        missing = [p for p in (args.paths or []) if not Path(p).exists()]
        if missing:
            print(i18n.t("cli.missing-paths", paths=", ".join(f"'{p}'" for p in missing)),
                  file=sys.stderr)
            return 2
        parts = split_by_project(args.paths or ["."])
        if not any(part.files for part in parts):
            # The paths exist but hold no sources at all: not an error (an empty directory is
            # a legitimate state of a fresh project), yet worth saying out loud - silence here
            # reads as "everything is clean".
            asked = args.paths or ["."]
            print(i18n.t("cli.nothing-collected", paths=", ".join(f"'{p}'" for p in asked)),
                  file=sys.stderr)
        checks = []
        for part in parts:
            job, part_settings = adopted, settings
            if len(parts) > 1 and adopted is not None and not args.as_ci:
                # Each root is checked by the job of its own checkout: the job of the first
                # one would lend the other worktree its baseline, and match none of its files.
                try:
                    job = cijob.find(part.asked, None, args.as_ci_job)
                except cijob.CiLintError as exc:
                    return _refuse_ci(exc, args)
                unknown = unknown_selectors(set(job.select))
                if unknown:
                    return _refuse_ci(cijob.CiLintError(
                        i18n.t("cli.unknown-selectors", selectors=", ".join(unknown)),
                    ), args)
                part_settings = own.with_job(job)
                if args.format == "text" and job.where() != adopted.where():
                    _describe_job(job, args)
            try:
                checks.append(_check_part(part, job, part_settings, args))
            except baseline.BaselineError as exc:
                print(str(exc), file=sys.stderr)
                return 2
    diagnostics = [d for check in checks for d in check.diagnostics]
    files = [f for check in checks for f in check.part.counted]
    if len(checks) > 1:
        carried = {rule.id for check in checks for rule in check.active}
        active = [rule for rule in RULES if rule.id in carried]
    fix_summary: dict[str, int] = {}
    for check in checks:
        for key, count in check.fix.items():
            fix_summary[key] = fix_summary.get(key, 0) + count

    if args.write_baseline:
        # Freeze mode: the findings become the baseline instead of a report. Deliberate debt -
        # the run itself succeeds regardless of severities.
        target = Path(args.write_baseline)
        data = baseline.write(target, diagnostics)
        print(
            i18n.t("cli.baseline-written", path=target,
                   diags=len(diagnostics), files=len(data["files"])),
            file=sys.stderr,
        )
        return 0

    # Every root is judged by its own baseline: the one named, the one of its CI job, or the
    # one found above its files.
    for check in checks:
        if check.settings.baseline:
            check.baseline = Path(check.settings.baseline)
        elif not check.settings.no_baseline:
            check.baseline = baseline.discover(check.part.counted)
            check.found = check.baseline is not None
    reach = shared_reach([(check.part, check.baseline) for check in checks])
    parts = [check.part for check in checks]
    for check in checks:
        if check.baseline is None:
            continue
        # The brief report names the baseline by what it suppressed, in its totals.
        if check.found and args.format == "text" and not brief:
            print(i18n.t("cli.baseline-found", path=check.baseline), file=sys.stderr)
        try:
            _judge_by_baseline(check, reach, nested_roots(check.part, parts), args)
        except baseline.BaselineError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    diagnostics = [d for check in checks for d in check.diagnostics]
    judged = [check for check in checks if check.suppressed is not None]
    suppressed = sum(check.suppressed or 0 for check in judged) if judged else None
    unused = sum(check.unused for check in judged)
    stale = [entry for check in judged for entry in check.stale]
    reworded = [entry for check in judged for entry in check.reworded]
    # One list per file: the parts that share a baseline count its unchecked entries
    # against their joint reach, and each of them holds the same list.
    not_checked: list[dict] = []
    counted_files: set[Path] = set()
    for check in judged:
        if check.baseline.resolve() not in counted_files:
            counted_files.add(check.baseline.resolve())
            not_checked.extend(check.not_checked)

    change = None
    if changed is not None:
        total = len(diagnostics)
        for check in checks:
            check.diagnostics = lint_scope.filter_diagnostics(check.diagnostics, changed)
        diagnostics = [d for check in checks for d in check.diagnostics]
        change = lint_scope.counts(args.since, changed, files, total, len(diagnostics))
        if args.format == "text":
            print(i18n.t("cli.since-summary", **change), file=sys.stderr)

    if brief:
        selection = {name: sorted(chosen) if chosen else None
                     for name, chosen in (("select", select), ("ignore", ignore),
                                          ("enable", enable))}
        code = _brief_report(args, diagnostics, len(files), active, selection, saved, suppressed)
        if code:
            return code
    elif args.format == "json":
        # Machine-readable: the whole payload on stdout (or in --out), nothing on stderr.
        payload = report.report(diagnostics, len(files))
        if change is not None:
            payload["summary"]["since"] = change
        if args.fix:
            payload["summary"].update(fix_summary)
        payload["summary"].update(environment.provenance(active))
        if len(checks) > 1:
            # A root of its own, a record of its own: the job and the baseline of each root
            # stand in its entry, the counts above are the sum of them.
            payload["summary"]["projects"] = [_part_record(check, args) for check in checks]
        else:
            if adopted is not None:
                # The record the MCP server already answered with, now in the terminal's
                # report too: which job of which file this verdict was judged by. Without it a
                # reader comparing a local run with a red pipeline had nothing to compare THE
                # SETS by, and the flag's whole promise is that the two agree.
                payload["summary"]["as_ci"] = adopted.as_dict(hint=not args.as_ci_job)
            if checks[0].suppressed is not None:
                payload["summary"].update(_baseline_record(checks[0]))
        if args.compact:
            payload = report.fit(report.compact(payload))
        _emit_report(json.dumps(payload, ensure_ascii=False), args.out)
    elif args.format == "codeclimate":
        # GitLab Code Quality report: the issue array on stdout, nothing on stderr.
        # Paths are made relative to the current directory - run from the repository root.
        _emit_report(json.dumps(report.codeclimate(diagnostics), ensure_ascii=False), args.out)
    else:
        if args.compact:
            lines = _compact_text_lines(diagnostics)
            if args.out:
                _emit_report("\n".join(lines), args.out)
            else:
                for line in lines:
                    print(line)
        elif args.out:
            lines = [d.format() for d in sorted(diagnostics, key=lambda x: x.sort_key())]
            _emit_report("\n".join(lines), args.out)
        else:
            for d in sorted(diagnostics, key=lambda x: x.sort_key()):
                print(d.format())
        n_xbsl = sum(1 for f in files if f.suffix == ".xbsl")
        n_yaml = sum(1 for f in files if f.suffix == ".yaml")
        n_err = sum(1 for d in diagnostics if d.severity.value == "error")
        print(
            i18n.t("cli.summary", files=len(files), xbsl=n_xbsl, yaml=n_yaml,
                   diags=len(diagnostics), errors=n_err),
            file=sys.stderr,
        )
        if len(checks) > 1:
            print(i18n.t("cli.projects", count=len(checks)), file=sys.stderr)
            for check in checks:
                print(_part_line(check), file=sys.stderr)
        print(environment.provenance_note(environment.provenance(active)), file=sys.stderr)
        if suppressed is not None:
            # The count names ENTRIES, as the text promises; `unused` counts the individual
            # suppressions behind them and lives in the json payload.
            print(
                i18n.t("cli.baseline-summary", suppressed=suppressed, unused=len(stale)),
                file=sys.stderr,
            )
            # A count nobody can act on sends people to rewrite the baseline and diff it:
            # the run names the keys that list and remove the entries it just counted.
            # Not said when the run already listed them - the answer is above.
            if stale and not (args.stale_baseline or args.prune_baseline):
                print(i18n.t("cli.baseline-stale-hint"), file=sys.stderr)
            # Said out loud only when there is something to say: a full run has nothing
            # here, and a line of zeros in every report teaches nobody anything.
            if not_checked:
                print(
                    i18n.t("cli.baseline-not-checked", count=len(not_checked),
                           **baseline.not_checked_split(not_checked)),
                    file=sys.stderr,
                )
            if reworded:
                print(i18n.t("cli.baseline-reworded", count=len(reworded)), file=sys.stderr)

    if args.fix:
        print(i18n.t("cli.fix-summary", fixed=fix_summary["fixed"],
                     files=fix_summary["files_changed"], left=len(diagnostics)), file=sys.stderr)

    return 1 if any(d.severity.value == "error" for d in diagnostics) else 0


def _server_main(command: str, argv: list[str]) -> int:
    """xbsl lsp|mcp|web - a dispatcher to the entry points of the same names."""
    sys.argv = [f"xbsl-{command}", *argv]
    if command == "lsp":
        from xbsl.lsp import main as server_main
    elif command == "mcp":
        from xbsl.mcp_server import main as server_main
    else:
        from xbsl.web import main as server_main
    server_main()
    return 0


def _extract_main(argv: list[str]) -> int:
    # The dataset generator (xbsl.extract) - the same code as tools/extract.py in a clone.
    from xbsl import extract as extract_package

    return extract_package.main(argv)


def _datadiff_main(argv: list[str]) -> int:
    from xbsl import datadiff

    return datadiff.cli_main(argv)


def _translate_main(argv: list[str]) -> int:
    from xbsl.translation import cli as translate_cli

    return translate_cli.cli_main(argv)


def _scaffold_run(name: str, argv: list[str]) -> int:
    """One scaffold command: the family's parser wants the command name back in front."""
    return _scaffold_main([name, *argv])


class Command(NamedTuple):
    """One top-level command - the single place `xbsl <command>` is registered (COMMANDS).

    The help epilog (_commands_help), the dispatch in main(), the reference generator
    (scripts/gen-cli-docs.py) and the help tests (tests/test_cli_docs.py) all read the
    registry: a new command is one record here plus its parser and handler, and every
    consumer picks it up. Before the registry each of them kept its own list, and a command
    missing from one of the lists was noticed by a red test or by a reader of the reference.
    """

    name: str
    #: i18n key of the one-line description in the help epilog.
    help: str
    #: The handler: takes the arguments after the command name, returns the exit code.
    run: Callable[[list[str]], int]
    #: The argparse factory when this module owns the parser - the help tests walk it; None
    #: when the command hands its arguments to another module's entry point.
    parser: Callable[[], argparse.ArgumentParser] | None = None
    #: i18n key of the name as the help prints it, when it says more than the name
    #: ("lint <paths>"); None prints the name itself.
    label: str | None = None
    #: The metadata scaffolding: the family shares one parser and one handler, the help
    #: lists it as prose and the reference gives it a chapter of subsections.
    scaffold: bool = False
    #: Whether the reference (docs/CLI*.md) carries a section of the command's own --help.
    reference: bool = True
    #: Import name of the optional dependency the command needs even to answer --help
    #: (the [lsp] and [mcp] extras); without it the tests skip the command.
    dependency: str | None = None


#: The top-level commands in the order the help lists them. The reference documents the
#: check mode as its opening block rather than as a section of `lint`, and describes
#: extract, data-diff and translate on the platform-data and translation pages, so those
#: four carry no section of their own.
COMMANDS: tuple[Command, ...] = (
    Command("lint", "cli.help.commands.lint-desc", _check_main, parser=build_parser,
            label="cli.help.commands.lint-name", reference=False),
    Command("lsp", "cli.help.server.lsp", partial(_server_main, "lsp"), dependency="pygls"),
    Command("mcp", "cli.help.server.mcp", partial(_server_main, "mcp"), dependency="mcp"),
    Command("web", "cli.help.server.web", partial(_server_main, "web")),
    Command("templates", "cli.help.commands.templates", _templates_main,
            parser=_templates_parser),
    Command("baseline", "cli.help.commands.baseline", _baseline_main, parser=_baseline_parser),
    Command("extract", "cli.help.commands.extract", _extract_main, reference=False),
    Command("data-diff", "cli.help.commands.data-diff", _datadiff_main, reference=False),
    Command("data-pack", "storage.pack", partial(storage_cli.main, "data-pack"), reference=False),
    Command("data-export", "storage.export", partial(storage_cli.main, "data-export"), reference=False),
    Command("data-verify", "storage.verify", partial(storage_cli.main, "data-verify"), reference=False),
    Command("data-prune", "storage.prune", partial(storage_cli.main, "data-prune"), reference=False),
    Command("translate", "cli.help.commands.translate", _translate_main, reference=False),
    Command("self-update", "cli.help.commands.self-update", _selfupdate_main,
            parser=_selfupdate_parser),
    Command("mcp-log", "cli.help.commands.mcp-log", _mcplog_main, parser=_mcplog_parser),
    Command("fold-comments", "cli.help.commands.fold-comments", _fold_main, parser=_fold_parser),
    *(Command(name, f"cli.help.scaf.{name}", partial(_scaffold_run, name),
              parser=_scaffold_parser, scaffold=True) for name in _META_COMMANDS),
)


def main(argv: list[str] | None = None) -> int:
    # The linter output is always UTF-8, regardless of the console encoding (matters for
    # Cyrillic and for redirection to a file/editor).
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass

    argv = list(sys.argv[1:] if argv is None else argv)
    # By name, not by argparse: the check mode accepts arbitrary paths, so a parser could not
    # tell a command from a file that happens to be called like one.
    for command in COMMANDS:
        if argv[:1] == [command.name]:
            return command.run(argv[1:])
    return _check_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
