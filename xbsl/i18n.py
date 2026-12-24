"""Language of the linter output: message catalogs and lookup.

A rule module registers its own messages next to the rules that emit them, so that a rule
and its wording cannot drift apart:

    MESSAGES = {
        "code/brackets.unclosed": {
            "ru": "Не закрыта скобка '{ch}'.",
            "en": "Unclosed bracket '{ch}'.",
        },
    }
    i18n.register(MESSAGES)

Keys are `<rule id>.title` for a rule title and `<rule id>.<variant>` for its messages;
non-rule text uses a `<module>.<name>` key. Placeholders are `str.format` fields and must be
the same in every language - `tests/test_i18n.py` enforces that. A brace that is part of the
text - `() [] {{}}` - has to be doubled, because every template is formatted.

The language is chosen by: set_lang() (CLI --lang) > env XBSL_LANG (or the pre-rename
XBSLLINT_LANG) > system locale > ru.
An unknown key is returned as is, so a plugin written against 0.3 - which passed literal
strings rather than keys - keeps working.

The --help text is translated too (the `cli.help.*` keys), including argparse's own
`-h/--help` - see ArgumentParser at the bottom of this module. The check-mode parser is
built after the language is resolved: cli.main reads --lang out of argv with
lang_from_argv() before build_parser(), because argparse learns --lang only when it parses.
The scaffolding and `templates` sub-parsers take no --lang, so their language comes from the
env variable or the locale.
"""

from __future__ import annotations

import argparse as _argparse
import locale as _locale
import os

LANGS = ("ru", "en")
DEFAULT_LANG = "ru"
ENV_LANG = "XBSL_LANG"
_ENV_LANG_LEGACY = "XBSLLINT_LANG"

_catalog: dict[str, dict[str, str]] = {}
_selected: str | None = None
_keywords: dict[str, str] | None = None

# Text of the adapters themselves (CLI summary, tool descriptions) - not tied to any one rule.
_CORE_MESSAGES = {
    "cli.summary": {
        "ru": "\nПроверено файлов: {files} ({xbsl} .xbsl, {yaml} .yaml); "
              "замечаний: {diags} (ошибок: {errors})",
        "en": "\nFiles checked: {files} ({xbsl} .xbsl, {yaml} .yaml); "
              "diagnostics: {diags} (errors: {errors})",
    },
    "cli.no-rules": {
        "ru": "(правила ещё не зарегистрированы)",
        "en": "(no rules registered yet)",
    },
    "cli.help.since": {
        "ru": "показать замечания в файлах, измененных с общей базы с указанной ревизией Git",
        "en": "show findings in files changed since the merge base with this Git revision",
    },
    "cli.since-needs-files": {
        "ru": "--since требует пути к файлам или каталогу Git",
        "en": "--since requires file paths or a Git directory",
    },
    "cli.since-conflict": {
        "ru": "--since нельзя использовать вместе с {flag}.",
        "en": "--since cannot be used with {flag}.",
    },
    "cli.since-summary": {
        "ru": "С {ref}: измененных проверенных файлов {changed_files}, "
              "замечаний в остальных файлах {other_diagnostics}.",
        "en": "Since {ref}: {changed_files} changed files checked, "
              "{other_diagnostics} findings in other files.",
    },
    "cli.unknown-selectors": {
        "ru": "Неизвестные селекторы правил: {selectors}. Укажите идентификатор правила, "
              "группу или ярус A, B, C, D. Список правил: xbsl --list-rules.",
        "en": "Unknown rule selectors: {selectors}. Use a rule ID, group or tier A, B, C, D. "
              "List rules with xbsl --list-rules.",
    },
    "cli.no-rules-selected": {
        "ru": "Под отбор не подошло ни одно правило: {keys}. Отбирают по id правила, группе "
              "(часть id до '/') или букве тира; всего правил: {total}.",
        "en": "No rule matched the selection: {keys}. A selection takes a rule id, a group "
              "(the part of the id before '/') or a tier letter; rules in all: {total}.",
    },
    "cli.no-rules-filter": {
        "ru": "Фильтр '{filter}' ничего не нашёл среди правил; ближайшие группы: {groups}",
        "en": "The filter '{filter}' matched no rule; groups closest to it: {groups}",
    },
    "cli.no-rules-filter-none": {
        "ru": "Фильтр '{filter}' ничего не нашёл среди правил, и ни одна группа не похожа",
        "en": "The filter '{filter}' matched no rule, and no group looks close to it",
    },
    "cli.rules-filter-needs-list": {
        "ru": "--rules-filter сужает список правил: добавьте --list-rules. Набор проверки "
              "отбирают --select/--ignore/--enable",
        "en": "--rules-filter narrows a rule listing: add --list-rules. A run's rule set is "
              "chosen by --select/--ignore/--enable",
    },
    "report.findings-hint": {
        "ru": "находок: {count}, это больше {limit} строк краткого ответа – позовите ещё раз "
              "без compact за полным списком или сузьте paths/select",
        "en": "{count} findings, over the {limit} compact lists - call again without compact "
              "for the full list, or narrow paths/select",
    },
    "report.written-hint": {
        "ru": "находок: {count}, это больше {limit} строк краткого ответа – полный список "
              "даст lint_paths по записанным файлам",
        "en": "{count} findings, over the {limit} a short answer lists - lint_paths on the "
              "written files gives them all",
    },
    "report.info-hint": {
        "ru": "находки уровня info сосчитаны, но не перечислены: {count} ({rules}) – список даст "
              "list_info=true или вызов без compact",
        "en": "info findings are counted, not listed: {count} ({rules}) - list_info=true or a "
              "call without compact lists them",
    },
    "report.more-rules": {
        "ru": "ещё правил: {count}",
        "en": "{count} more rules",
    },
    "report.truncated": {
        "ru": "ответ урезан до {limit} знаков: списки, показанные не целиком, названы в "
              "truncated. Полный ответ даст вызов без compact либо более узкие paths/select; "
              "в файл его пишет xbsl <пути> --format json --out ФАЙЛ",
        "en": "the answer is cut to {limit} characters: the lists shown in part are named in "
              "truncated. The whole answer is a call without compact or narrower "
              "paths/select; xbsl <paths> --format json --out FILE writes it to a file",
    },
    "cli.projects": {
        "ru": "Проектов: {count}, каждый проверен отдельно:",
        "en": "Projects: {count}, each checked on its own:",
    },
    "cli.project-line": {
        "ru": "  {root}: файлов: {files}, замечаний: {diags} (ошибок: {errors})",
        "en": "  {root}: files: {files}, diagnostics: {diags} (errors: {errors})",
    },
    "cli.project-baselined": {
        "ru": "; погашено списком принятых {path}: {count}",
        "en": "; suppressed by the baseline {path}: {count}",
    },
    "cli.project-outside": {
        "ru": "вне проектов",
        "en": "outside any project",
    },
    "cli.baseline-several": {
        "ru": "Пути относятся к проектам с разными списками принятых замечаний: {paths}. Список "
              "меняется по одному файлу – запустите команду для каждого проекта отдельно либо "
              "назовите файл явно",
        "en": "The paths belong to projects with different baselines: {paths}. A baseline is "
              "changed one file at a time - run the command for each project separately, or "
              "name the file",
    },
    "mcp.param-required": {
        "ru": "Укажите параметр {param} (допустимы также: {aliases}).",
        "en": "Provide parameter '{param}' (aliases: {aliases}).",
    },
    "mcp.param-required-single": {
        "ru": "Укажите обязательный параметр {param}.",
        "en": "Provide required parameter '{param}'.",
    },
    "mcp.param-conflict": {
        "ru": "Параметры {first} и {second} переданы с разными значениями – укажите один из них.",
        "en": "Parameters '{first}' and '{second}' were passed with different values - pass only one.",
    },
    "code/unused-method.off": {
        "ru": "признак мёртвого кода неотличим от вызова по имени: метод могут звать строкой из HTML-вставки или ключом yaml. Проверка нарочно консервативна, но остаток ложных возможен – включайте, когда ищете мёртвый код целенаправленно",
        "en": "a dead method is indistinguishable from one called by name: a string inside an HTML insert or a yaml key. The check is deliberately conservative, yet false positives remain - enable it when you are hunting dead code on purpose",
    },
    "code/client-available-unused.off": {
        "ru": "клиентский вызов бывает не виден статически: метод зовут строкой из HTML-вставки или обработчиком, который дописывает разметку. Проверка нарочно считает употреблением любое упоминание в клиентском окружении, в yaml и в строке, но остаток ложных возможен – включайте, когда ревизуете поверхность, открытую клиенту",
        "en": "a client call is not always visible statically: a method may be called by name from a string of an HTML insert, or by a handler that writes markup. The check deliberately counts any mention in a client environment, in a yaml or in a string as a use, yet false positives remain - enable it when auditing the surface open to the client",
    },
    "code/resource-replace-absent.off": {
        "ru": "проверка читает все модули проекта и его файлы ресурсов, а заполнять разметку ресурсов заменами – решение самого проекта. Включайте, если проект подставляет значения в метки своих css, html или svg",
        "en": "the check reads every module of the project and its resource files, and filling resource markup by replacements is the project's own choice. Enable it when the project puts values into labels of its css, html or svg files",
    },
    "code/resource-label-unfilled.off": {
        "ru": "проверка читает все модули проекта и его файлы ресурсов, и полноту цепочки замен она выводит из мест вызова. Включайте, если проект подставляет значения в метки своих css, html или svg",
        "en": "the check reads every module of the project and its resource files, and it infers that a chain of replacements is complete from the places it is called. Enable it when the project puts values into labels of its css, html or svg files",
    },
    "code/duplicate-method-body.off": {
        "ru": "две одинаковых обвязки не всегда обязаны стать одним методом: общий код формы объекта иногда дешевле повторить, чем связать модули зависимостью. Включайте, когда собираетесь выносить общее",
        "en": "two identical wrappers do not always have to become one method: shared object-form code is sometimes cheaper repeated than tied into a dependency. Enable it when you are about to extract the shared part",
    },
    "yaml/duplicate-subtree.off": {
        "ru": "мера одинаковости - решение проекта: две формы списка одного вида похожи "
              "законно, и порог, с которого похожесть становится копией, задаёт не линтер. "
              "Включайте, когда собираетесь выносить общий компонент",
        "en": "how much sameness is too much is a decision of the project: two list forms of "
              "one kind are legitimately alike, and the threshold at which likeness becomes a "
              "copy is not the linter's to set. Enable it when you are about to extract a "
              "shared component",
    },
    "yaml/size-needs-no-stretch.off": {
        "ru": "у части компонентов размер без явного запрета растягивания работает законно (у родителя нет свободного места по этой оси, статически это не решается) – предупреждение дало бы ложные. Зовите точечно, когда видите симптом: пустое место или раздутые соседи",
        "en": "for some components a size without an explicit stretch ban is perfectly valid (the parent has no leftover space along that axis, which is not statically decidable) - a warning would be false. Enable it point-blank when you see the symptom: blank space or inflated neighbours",
    },
    "yaml/matrix-group-max-width.off": {
        "ru": "числовой максимум законен, пока группа не попадает на узкий экран: страница только для десктопа живёт с ним нормально. Включайте, когда на телефоне контент уходит за правый край",
        "en": "a numeric maximum is legitimate until the group reaches a narrow screen: a desktop-only page lives with it fine. Enable it when a phone shows content running off the right edge",
    },
    "yaml/card-literal-stretch-weight.off": {
        "ru": "карточка, живущая только в широком ряду, носит литеральный вес законно – там нулевая база относится к ширине и делит её поровну. Включайте, когда на телефоне карточка схлопнулась в строку",
        "en": "a card that lives only in a wide row carries a literal weight legitimately - there the zero basis applies to the width and shares it evenly. Enable it when a phone collapses a card into one line",
    },
    "yaml/dynlist-column-sort-lost.off": {
        "ru": "находка верна (заголовок такой колонки правда не сортирует), но нужна ли сортировка именно ей – из файла не видно: значок статуса или служебная колонка не сортируются законно. Включайте, когда заголовок не реагирует и вы ищете причину",
        "en": "the finding is true (such a header really does not sort), but whether that column was meant to sort is not visible from the file: a status badge or a service column is legitimately unsortable. Enable it when a header does not react and you are looking for the reason",
    },
    "code/url-params-partial-encoding.off": {
        "ru": "видны ли статически '&' и '=' в значениях – нет: вызов с заведомо простыми значениями (state, фиксированный scope, случайный токен) легален и обычен. Включайте точечно, когда среди значений может оказаться адрес",
        "en": "whether a value carries '&' or '=' is not statically visible: a call with known-plain values (a state, a fixed scope, a random token) is legitimate and common. Enable it point-wise when an address can end up among the values",
    },
    "typography/em-dash.off": {
        "ru": "типографика – соглашение ПРОЕКТА, а не платформы: у одной команды длинное тире запрещено, у другой принято. Движок правило несёт, но включает его профиль проекта (точка расширения xbsl.severity), а не умолчание",
        "en": "typography is a PROJECT convention rather than a platform one: one team bans the em dash, another uses it. The engine ships the rule but a project profile turns it on (the xbsl.severity entry point), not the default",
    },
    "typography/guillemets-comment.off": {
        "ru": "типографика – соглашение ПРОЕКТА, а не платформы; включается профилем проекта (точка расширения xbsl.severity)",
        "en": "typography is a PROJECT convention rather than a platform one; a project profile turns it on (the xbsl.severity entry point)",
    },
    "typography/yo-in-text.off": {
        "ru": "буква 'ё' в подписях – соглашение ПРОЕКТА, а не платформы: в интерфейсах 1С она не используется, а другая команда пишет её сознательно. Включается профилем проекта (точка расширения xbsl.severity)",
        "en": "the letter 'ё' in labels is a PROJECT convention rather than a platform one: 1C interfaces do without it, while another team writes it on purpose. A project profile turns it on (the xbsl.severity entry point)",
    },
    "cli.rule-off": {
        "ru": "выключено, потому что",
        "en": "off because",
    },
    "cli.rule-param": {
        "ru": "параметр {name} = {value} (умолчание {default}, env {env}) – {doc}",
        "en": "parameter {name} = {value} (default {default}, env {env}) - {doc}",
    },
    "cli.run-params": {
        "ru": "Параметры правил изменены переменными среды: {params} – замечания этой "
              "проверки отличаются от замечаний с умолчаниями",
        "en": "Rule parameters changed by environment variables: {params} - the findings of "
              "this run differ from a run on the defaults",
    },
    "cli.data-error": {
        "ru": "Ошибка данных Элемента: {error}",
        "en": "Element data error: {error}",
    },
    "cli.stdin-needs-filename": {
        "ru": "Режиму --stdin нужен --filename (напр. Форма.xbsl): по расширению определяется вид файла.",
        "en": "--stdin needs --filename (e.g. Form.xbsl): the extension sets the file kind.",
    },
    "cli.index-single-path": {
        "ru": "Режиму --index нужен ровно один путь – корень индексируемого проекта.",
        "en": "--index takes exactly one path – the root of the project to index.",
    },
    "cli.index-missing-path": {
        "ru": "Путь '{path}' не существует.",
        "en": "Path '{path}' does not exist.",
    },
    "cli.missing-paths": {
        "ru": "Нечего проверять: путь не существует – {paths}.",
        "en": "Nothing to check: no such path - {paths}.",
    },
    "cli.nothing-collected": {
        "ru": "Внимание: по указанным путям не найдено ни одного исходника ({paths}). "
              "Проверьте путь – каталог проекта, файл .xbsl/.yaml/.xbql.",
        "en": "Warning: the given paths hold no sources at all ({paths}). Check the path - "
              "a project directory, an .xbsl/.yaml/.xbql file.",
    },
    "cli.baseline-found": {
        "ru": "Найден список принятых замечаний проекта: {path} (отключить – ключом --no-baseline)",
        "en": "Project baseline found: {path} (disable it with --no-baseline)",
    },
    "cli.baseline-stale-entry": {
        "ru": "устаревшая запись списка принятых: {path} [{rule}] x{count} – {message}",
        "en": "stale baseline entry: {path} [{rule}] x{count} - {message}",
    },
    "cli.baseline-stale-reason": {
        "ru": "    причина записи: {reason}",
        "en": "    the entry's reason: {reason}",
    },
    "cli.baseline-pruned": {
        "ru": "Список принятых очищен: {path} (удалено записей: {removed})",
        "en": "Baseline pruned: {path} ({removed} entries removed)",
    },
    "cli.baseline-pruned-reasons": {
        "ru": "Из снятых записей несли причину: {count} – после коммита их текст остаётся "
              "только в истории git",
        "en": "Of the removed entries {count} carried a reason - after the commit their text "
              "lives on only in the git history",
    },
    "cli.baseline-summary": {
        "ru": "Погашено списком принятых: {suppressed}; устаревших записей: {unused}",
        "en": "Suppressed by the baseline: {suppressed}; stale baseline entries: {unused}",
    },
    "cli.baseline-stale-hint": {
        "ru": "Показать устаревшие записи: --stale-baseline; снять их из файла: "
              "--prune-baseline",
        "en": "Show the stale entries: --stale-baseline; remove them from the file: "
              "--prune-baseline",
    },
    "cli.baseline-reworded": {
        "ru": "Записей списка принятых с прежним текстом сообщения: {count}. Правило изменило "
              "формулировку, и запись совпала с находкой по файлу и значениям. Перепишите "
              "список через --write-baseline: причины записей сохранятся",
        "en": "Baseline entries with an earlier message text: {count}. The rule reworded its "
              "message, and each entry matched its finding by file and values. Rewrite the "
              "baseline with --write-baseline: the reasons of the entries are kept",
    },
    "cli.baseline-not-checked": {
        "ru": "Записей списка принятых не проверено: {count} – их правил не было в наборе этой "
              "проверки ({rules}) либо их файлы лежат вне проверенных путей ({paths}); "
              "устаревшими они не считаются и при чистке не снимаются",
        "en": "Baseline entries not checked: {count} - their rules were not in this run's "
              "set ({rules}) or their files lie outside the checked paths ({paths}); "
              "they do not count as stale and pruning leaves them alone",
    },
    "cli.run-set": {
        "ru": "Набор проверки: xbsl {engine}; надстройки: {plugins}; правил активно: "
              "{active} из {total} (из надстроек: {plugin})",
        "en": "Run set: xbsl {engine}; plugins: {plugins}; rules active: "
              "{active} of {total} (from plugins: {plugin})",
    },
    "cli.plugins-none": {
        "ru": "нет",
        "en": "none",
    },
    "cli.baseline-added-entry": {
        "ru": "добавлено в список принятых: {path} [{rule}] +{count} – {message}",
        "en": "added to the baseline: {path} [{rule}] +{count} - {message}",
    },
    "cli.baseline-added": {
        "ru": "Список принятых дополнен: {path} (находок: {count}, записей: {entries})",
        "en": "Baseline extended: {path} ({count} findings in {entries} entries)",
    },
    "cli.baseline-nothing-to-add": {
        "ru": "Новых находок нет – список принятых не изменён: {path}",
        "en": "No new findings - the baseline is unchanged: {path}",
    },
    "cli.baseline-unknown-rule": {
        "ru": "Правило не найдено: {rule} (список – xbsl --list-rules)",
        "en": "Unknown rule: {rule} (the list: xbsl --list-rules)",
    },
    "cli.baseline-none-to-extend": {
        "ru": "Список принятых не найден выше проверяемых путей – укажите --baseline либо создайте "
              "файл: xbsl <пути> --write-baseline .xbsllint-baseline",
        "en": "No baseline above the checked paths - pass --baseline or create the file: "
              "xbsl <paths> --write-baseline .xbsllint-baseline",
    },
    "cli.baseline-written": {
        "ru": "Список принятых записан: {path} ({diags} замечаний в {files} файлах)",
        "en": "Baseline written: {path} ({diags} findings in {files} files)",
    },
    "cli.fix-summary": {
        "ru": "Исправлено замечаний: {fixed} в {files} файлах; осталось: {left}",
        "en": "Fixed findings: {fixed} in {files} files; remaining: {left}",
    },
    "cli.fix-needs-files": {
        "ru": "Режим --fix пишет файлы на диске и несовместим с --stdin.",
        "en": "--fix writes files on disk and is incompatible with --stdin.",
    },
    "cli.fix-conflicts-baseline": {
        "ru": "Режим --fix несовместим с --write-baseline / --prune-baseline.",
        "en": "--fix is incompatible with --write-baseline / --prune-baseline.",
    },
    "engine.param-bad-value": {
        "ru": "Значение '{value}' в переменной {env} не разобрано – взято умолчание "
              "{default}. Список параметров правил – xbsl --list-rules.",
        "en": "The value '{value}' in {env} was not understood - the default {default} "
              "stands. The parameters of the rules: xbsl --list-rules.",
    },
    "engine.rule-crashed": {
        "ru": "Правило упало и пропущено, остальные отработали: {error}. "
              "Это ошибка самого линтера – сообщите о ней.",
        "en": "The rule crashed and was skipped, the others ran: {error}. "
              "This is a bug in the linter itself – please report it.",
    },
    "engine.rule-crashed-stale": {
        "ru": "Правило упало и пропущено, остальные отработали: {error}. Но {stale}.",
        "en": "The rule crashed and was skipped, the others ran: {error}. But {stale}.",
    },
    # -- help: check-mode argparse help (cli.py build_parser / _commands_help) --
    "cli.help.usage": {
        "ru": "%(prog)s [пути] [опции]        (без команды: проверка исходников)\n"
              "       %(prog)s <команда> [опции]",
        "en": "%(prog)s [paths] [options]       (no command: check the sources)\n"
              "       %(prog)s <command> [options]",
    },
    "cli.help.description": {
        "ru": "Линтер исходников 1С:Элемент (пары .yaml/.xbsl).\n\n"
              "Без команды проверяет указанные пути – это режим по умолчанию.\n"
              "Команды ниже адресуют остальные части инструментария.",
        "en": "Linter for 1C:Element sources (.yaml/.xbsl pairs).\n\n"
              "With no command it checks the given paths – this is the default mode.\n"
              "The commands below address the other parts of the toolkit.",
    },
    "cli.help.paths": {
        "ru": "файлы или каталоги для проверки",
        "en": "files or directories to check",
    },
    "cli.help.select": {
        "ru": "проверять только эти правила (через запятую или повтором флага: id, группа – "
              "часть id до '/' (напр. style) – или буква тира A/B/C/D)",
        "en": "check only these rules (comma-separated or by repeating the flag: id, group – "
              "the part of the id before '/' (e.g. style) – or a tier letter A/B/C/D)",
    },
    "cli.help.ignore": {
        "ru": "исключить эти правила (через запятую или повтором флага: id, группа или буква тира)",
        "en": "exclude these rules (comma-separated or by repeating the flag: id, group or tier letter)",
    },
    "cli.help.enable": {
        "ru": "добавить выключенные по умолчанию правила ПОВЕРХ стандартного набора "
              "(--select набор заменяет); формы значений те же",
        "en": "add rules disabled by default ON TOP of the standard set "
              "(--select replaces the set); the value forms are the same",
    },
    "cli.help.other-system": {
        "ru": "другая система, которую проект называет в комментариях: имя рядом с ней "
              "comment/unknown-name не судит. Повторяемый; несколько имен через запятую",
        "en": "another system the project names in its comments: comment/unknown-name does not "
              "judge a name next to it. Repeatable; several names comma-separated",
    },
    "cli.help.as-ci": {
        "ru": "проверять тем же набором правил, что и задача CI проекта: ключи --select/"
              "--ignore/--enable и список принятых замечаний берутся из .gitlab-ci.yml (или "
              "рабочего процесса GitHub) рядом с проектом; файл можно назвать явно",
        "en": "check by the rule set the project's CI job runs: the --select/--ignore/--enable "
              "flags and the baseline come from .gitlab-ci.yml (or a GitHub workflow) "
              "next to the project; the file can be named explicitly",
    },
    "cli.help.as-ci-job": {
        "ru": "какую задачу файла CI брать: конвейер запускает линтер не один раз, когда "
              "проект проверяет второе дерево (перевод) своим набором; имя можно назвать "
              "частью (--as-ci-job english), включает --as-ci",
        "en": "which job of the CI file to take: a pipeline runs the linter more than once "
              "when the project checks a second tree (a translation) by a set of its own; a "
              "part of the name is enough (--as-ci-job english), implies --as-ci",
    },
    "cli.help.baseline": {
        "ru": "гасить находки, записанные в файл принятых замечаний (его создаёт "
              "--write-baseline); новые находки выводятся как обычно",
        "en": "suppress findings frozen in a baseline file (created by --write-baseline); "
              "new findings are reported as usual",
    },
    "cli.help.no-baseline": {
        "ru": "не искать файл принятых замечаний рядом с исходниками (по умолчанию найденный "
              ".xbsllint-baseline применяется сам)",
        "en": "do not look for a baseline file next to the sources (by default a discovered "
              ".xbsllint-baseline is applied on its own)",
    },
    "cli.help.stale-baseline": {
        "ru": "перечислить записи файла принятых, которые больше ничего не гасят, с их "
              "причинами (вместе с --baseline)",
        "en": "list the baseline entries that no longer suppress anything, with their "
              "reasons (together with --baseline)",
    },
    "cli.help.prune-baseline": {
        "ru": "перечислить устаревшие записи файла принятых с их причинами и удалить их из "
              "файла (вместе с --baseline; порядок файла и счётчики живых записей не трогаются)",
        "en": "list the stale baseline entries with their reasons and remove them from the "
              "file (together with --baseline; the file's order and the counts of live "
              "entries are left alone)",
    },
    "cli.help.write-baseline": {
        "ru": "вместо отчёта записать все текущие находки в файл принятых замечаний "
              "(заморозить долг; пути в файле – относительно его каталога)",
        "en": "instead of a report, write all current findings to a baseline file "
              "(freeze the debt; paths in the file are relative to its directory)",
    },
    "cli.help.fix": {
        "ru": "применить однозначные правки оформления и кода вне списка принятых "
              "замечаний и вывести оставшиеся",
        "en": "apply unambiguous formatting and code fixes outside the baseline "
              "and report the remaining findings",
    },
    "cli.help.jobs": {
        "ru": "процессов для файловых правил: 0 – авто (включается на больших проверках), "
              "1 – последовательно, N – явное число процессов",
        "en": "processes for file-scope rules: 0 – auto (turns on for large runs), "
              "1 – sequential, N – an explicit number of worker processes",
    },
    "cli.help.list-rules": {
        "ru": "вывести список правил (с их параметрами и величинами) и выйти; вместе с "
              "--select/--ignore список сужается так же, как набор проверки, а --rules-filter "
              "сужает его ещё; с --format json те же записи выводятся для машинной обработки",
        "en": "print the list of rules (with their parameters and values) and exit; together "
              "with --select/--ignore the list narrows the way a run's rule set does, and "
              "--rules-filter narrows it further; with --format json the same records are "
              "printed as data",
    },
    "cli.help.rules-filter": {
        "ru": "сузить --list-rules. Слово, совпадающее с именем группы (часть id до '/'), "
              "выводит только эту группу; любое другое ищется как подстрока id или слово "
              "названия либо описания – весь текст i18n под id правила (название и шаблоны "
              "сообщений) на любом из языков, плюс докстринг по-английски; docs/RULES.md не "
              "читается. Без учёта регистра; сочетается с --select/--ignore",
        "en": "narrow --list-rules. A word that IS a group (the part of an id before '/') "
              "lists that group alone; any other word is looked for as an id substring or a "
              "word of the title or description - every i18n text registered under the "
              "rule's id (the title and its message templates), in either language, plus "
              "the English docstring; docs/RULES.md is not read. Case-insensitive; combines "
              "with --select/--ignore",
    },
    "cli.help.where": {
        "ru": "показать установку движка, интерпретатор и данные Элемента (путь, источник, версии) и выйти",
        "en": "show the engine location, interpreter and Element data (path, source, versions) and exit",
    },
    "cli.help.element-version": {
        "ru": "версия данных Элемента (по умолчанию – env XBSL_ELEMENT_VERSION, а без него – "
              "default в index.json корня данных)",
        "en": "Element data version (default: env XBSL_ELEMENT_VERSION, otherwise the default "
              "in index.json of the data root)",
    },
    "cli.help.data-dir": {
        "ru": "корень данных Элемента (каталог с index.json); также env XBSL_DATA_DIR",
        "en": "Element data root (a directory with index.json); also env XBSL_DATA_DIR",
    },
    "cli.help.lang": {
        "ru": "язык вывода линтера (по умолчанию: env XBSL_LANG / локаль системы / ru)",
        "en": "linter output language (default: env XBSL_LANG / system locale / ru)",
    },
    "cli.help.format": {
        "ru": "формат вывода: text (по умолчанию), json (машиночитаемый: diagnostics + summary) "
              "или codeclimate (отчёт GitLab Code Quality – виджет в merge request)",
        "en": "output format: text (default), json (machine-readable: diagnostics + summary) "
              "or codeclimate (a GitLab Code Quality report – the merge request widget)",
    },
    "cli.help.out": {
        "ru": "записать отчёт проверки в файл UTF-8 без BOM вместо stdout (перенаправление "
              "оболочки на Windows добавляет BOM, и разбор JSON на нём падает); "
              "действует для всех значений --format",
        "en": "write the check report to a UTF-8 file without BOM instead of stdout "
              "(shell redirection on Windows adds a BOM that breaks JSON parsing); "
              "applies to every --format value",
    },
    "cli.help.summary": {
        "ru": "вывести вместо находок их счёт по правилам: правило, число файлов и находок, "
              "а под таблицей итог запуска",
        "en": "print the counts by rule instead of the findings: the rule, its files and its "
              "findings, with the totals of the run below",
    },
    "cli.help.compact": {
        "ru": "краткий вывод: в JSON убрать by_file, сократить as_ci и ограничить список находок "
              "(как compact в MCP lint_paths); в тексте вывести ошибки целиком и короткий список "
              "находок либо сводку по правилам",
        "en": "compact output: in json drop by_file, narrow as_ci and cap the finding list "
              "(same shape as compact in MCP lint_paths); in text print errors in full with a "
              "short finding list or per-rule counts",
    },
    "cli.compact-conflict": {
        "ru": "--compact не сочетается с {flag}",
        "en": "--compact does not combine with {flag}",
    },
    "cli.compact-findings-hint": {
        "ru": "находок: {count} (больше предела {limit} для --compact) – уберите --compact "
              "для полного списка",
        "en": "{count} findings (over the {limit} limit for --compact) - omit --compact "
              "for the full list",
    },
    "cli.compact-info-hint": {
        "ru": "находки уровня info сосчитаны, но не перечислены: {count} ({rules}) – уберите "
              "--compact для полного списка",
        "en": "info findings are counted, not listed: {count} ({rules}) - omit --compact "
              "for the full list",
    },
    "cli.help.compare": {
        "ru": "сравнить находки с запуском, сохранённым в ФАЙЛ, и вывести только разницу: что "
              "появилось и что исчезло; этот запуск сохраняется в тот же файл. Первый запуск "
              "выводит счёт, как --summary",
        "en": "compare the findings with the run saved in FILE and print only the difference: "
              "what appeared and what disappeared; this run is saved to the same file. The "
              "first run prints the counts, as --summary does",
    },
    "cli.summary-conflict": {
        "ru": "--summary и --compare выводят свой отчёт и не сочетаются с {flag}",
        "en": "--summary and --compare print a report of their own and do not combine "
              "with {flag}",
    },
    "cli.help.stdin": {
        "ru": "проверить один буфер из stdin (для интеграции с редактором); "
              "вид файла и путь в позициях задаёт --filename",
        "en": "check a single buffer from stdin (for editor integration); "
              "--filename sets the file kind and the reported path",
    },
    "cli.help.index": {
        "ru": "вместо проверки вывести JSON-индекс проекта (объекты, методы, компоненты форм) "
              "для навигации в редакторе; путь – корень проекта",
        "en": "instead of checking, print a JSON project index (objects, methods, form components) "
              "for editor navigation; the path is the project root",
    },
    "cli.help.filename": {
        "ru": "имя проверяемого буфера при --stdin (напр. Форма.xbsl); расширение задаёт вид файла",
        "en": "name of the buffer checked with --stdin (e.g. Form.xbsl); the extension sets the file kind",
    },
    "cli.help.meta.rule-selector": {
        "ru": "ID/ГРУППА/ТИР",
        "en": "ID/GROUP/TIER",
    },
    "cli.help.meta.file": {
        "ru": "ФАЙЛ",
        "en": "FILE",
    },
    "cli.help.meta.job": {
        "ru": "ЗАДАЧА",
        "en": "JOB",
    },
    "cli.help.meta.system": {
        "ru": "СИСТЕМА",
        "en": "SYSTEM",
    },
    "cli.help.meta.version": {
        "ru": "ВЕРСИЯ",
        "en": "VERSION",
    },
    "cli.help.meta.dir": {
        "ru": "КАТАЛОГ",
        "en": "DIR",
    },
    "cli.help.meta.name": {
        "ru": "ИМЯ",
        "en": "NAME",
    },
    "cli.help.meta.word": {
        "ru": "СЛОВО",
        "en": "WORD",
    },
    "cli.help.server.lsp": {
        "ru": "сервер LSP для редактора",
        "en": "LSP server for the editor",
    },
    "cli.help.server.mcp": {
        "ru": "сервер MCP для агента",
        "en": "MCP server for the agent",
    },
    "cli.help.server.web": {
        "ru": "веб-панель",
        "en": "web panel",
    },
    # argparse always prints its own -h/--help in English (see i18n.ArgumentParser).
    "cli.help.group.positional": {
        "ru": "аргументы",
        "en": "positional arguments",
    },
    "cli.help.group.options": {
        "ru": "параметры",
        "en": "options",
    },
    "cli.help.help": {
        "ru": "показать эту справку и выйти",
        "en": "show this help message and exit",
    },
    "cli.help.version": {
        "ru": "показать версию и путь установки движка и выйти",
        "en": "show the version and engine location and exit",
    },
    "cli.version.plugins": {
        "ru": "надстройки: {list}",
        "en": "plugins: {list}",
    },
    "cli.version.location": {
        "ru": "установка: {path}",
        "en": "location: {path}",
    },
    "cli.where.location": {
        "ru": "установка: {path}",
        "en": "location: {path}",
    },
    "cli.where.python": {
        "ru": "интерпретатор: {path}",
        "en": "interpreter: {path}",
    },
    "cli.help.commands.header": {
        "ru": "команды:",
        "en": "commands:",
    },
    "cli.help.commands.lint-name": {
        "ru": "lint <пути>",
        "en": "lint <paths>",
    },
    "cli.help.commands.lint-desc": {
        "ru": "проверить исходники – то же, что без команды",
        "en": "check the sources – the same as with no command",
    },
    "cli.help.commands.templates": {
        "ru": "шаблоны кода: list, export, import, save",
        "en": "code templates: list, export, import, save",
    },
    "cli.help.commands.baseline": {
        "ru": "список принятых замечаний: add – дописать находки одного правила с причиной",
        "en": "the baseline of accepted findings: add - append one rule's findings with a reason",
    },
    "cli.help.bl.description": {
        "ru": "Список принятых замечаний: точечные правки файла.\n\n"
              "Полный снимок пишет режим проверки (xbsl <пути> --write-baseline ФАЙЛ). Здесь "
              "отдельные находки дописываются, а остальное не перезаписывается.",
        "en": "Baseline: targeted edits of the accepted findings file.\n\n"
              "A full snapshot is written by the check mode (xbsl <paths> --write-baseline FILE). "
              "Here single findings are appended without rewriting the rest.",
    },
    "cli.help.bl.add": {
        "ru": "дописать в список принятых новые находки одного правила по указанным путям: "
              "порядок и чужие причины не трогаются, повторный вызов ничего не меняет",
        "en": "append the new findings of one rule under the given paths to the baseline: "
              "order and other reasons stay untouched, a repeated call changes nothing",
    },
    "cli.help.bl.paths": {
        "ru": "файлы или каталоги, находки которых заморозить",
        "en": "files or directories whose findings to freeze",
    },
    "cli.help.bl.rule": {
        "ru": "правило (группа или уровень – как в --select), находки которого дописать; "
              "можно повторять",
        "en": "the rule (a group or a tier - as in --select) whose findings to append; "
              "repeatable",
    },
    "cli.help.bl.reason": {
        "ru": "причина исключения: пишется в новые записи и в записи без причины, "
              "записанные причины не заменяются",
        "en": "the reason for the exclusion: written on new entries and on entries without "
              "one, recorded reasons are never replaced",
    },
    "cli.help.bl.baseline": {
        "ru": "файл принятых замечаний; без флага ищется .xbsllint-baseline над проверяемыми "
              "путями",
        "en": "the baseline file; without the flag .xbsllint-baseline is looked up above "
              "the checked paths",
    },
    "cli.help.bl.format": {
        "ru": "формат вывода: text – список добавленного, json – "
              "{{baseline, added, findings, written}}",
        "en": "output format: text - the list of what was added, json - "
              "{{baseline, added, findings, written}}",
    },
    "cli.help.commands.self-update": {
        "ru": "обновить xbsl распаковкой колеса с PyPI",
        "en": "update xbsl by unpacking the wheel from PyPI",
    },
    "cli.help.commands.fold-comments": {
        "ru": "свернуть комментарии yaml в описание узла, которое читает среда разработки: по "
              "умолчанию только показать план",
        "en": "fold the yaml comments into the description of the node the environment reads: "
              "by default only show the plan",
    },
    "cli.help.fold-paths": {
        "ru": "файлы и каталоги с описаниями элементов",
        "en": "files and directories with element descriptions",
    },
    "cli.help.fold-write": {
        "ru": "записать свернутые файлы; файл, не прошедший проверку, не пишется",
        "en": "write the folded files; a file that fails the audit is not written",
    },
    "cli.help.fold-all": {
        "ru": "применить и предложенные переносы - те, что можно прочитать двояко",
        "en": "apply the proposed moves too - the ones that may be read two ways",
    },
    "cli.help.fold-format": {
        "ru": "формат вывода: text - план и разница, json - для агентов",
        "en": "output format: text - the plan and the diff, json - for agents",
    },
    "lsp.restart-button": {
        "ru": "Перезапустить",
        "en": "Restart",
    },
    "cli.help.fold-compact": {
        "ru": "кратко: переносы по файлам и спорные переносы вместо каждого переноса и разницы "
              "(с --format json - краткий отчет, как у meta_fold_comments с compact)",
        "en": "briefly: the moves counted per file and the disputed ones instead of every move "
              "and the diff (with --format json - the short report meta_fold_comments gives "
              "with compact)",
    },
    "cli.help.commands.mcp-log": {
        "ru": "журнал MCP-сервера: когда серверы запускались, как завершились и кто их остановил",
        "en": "the MCP server journal: when servers started, how they ended and who stopped them",
    },
    "cli.help.mcplog-last": {
        "ru": "сколько последних событий показать (по умолчанию 20; 0 – все)",
        "en": "how many newest events to show (default 20; 0 - all)",
    },
    "cli.help.mcplog-json": {
        "ru": "события в JSON, по объекту на строку журнала",
        "en": "the events as JSON, an object per journal line",
    },
    # -- mcp-log: the journal of MCP server lives (mcpjournal.py) --
    "mcplog.path": {"ru": "журнал: {path}", "en": "journal: {path}"},
    "mcplog.empty": {
        "ru": "записей нет: сервер с этим журналом еще не запускался",
        "en": "no records: no server has started with this journal yet",
    },
    "mcplog.start": {
        "ru": "запущен сервер xbsl {version}, родительский процесс {parent}",
        "en": "server xbsl {version} started, parent process {parent}",
    },
    "mcplog.exit.input-closed": {
        "ru": "завершился: клиент закрыл соединение",
        "en": "ended: the client closed the connection",
    },
    "mcplog.exit.interrupted": {"ru": "завершился: прерван", "en": "ended: interrupted"},
    "mcplog.exit.failed": {"ru": "завершился сбоем: {error}", "en": "ended with a failure: {error}"},
    "mcplog.stopped": {
        "ru": "остановлен процесс {target} ({name}): {reason}",
        "en": "process {target} ({name}) stopped: {reason}",
    },
    "mcplog.stale.version": {
        "ru": "сервер {loaded} увидел на диске {on_disk} (вызов {tool}): инструменты отвечают "
              "отказом до перезапуска",
        "en": "server {loaded} saw {on_disk} on disk (call {tool}): the tools refuse until a "
              "restart",
    },
    "mcplog.stale.sources": {
        "ru": "исходники движка {loaded} на диске изменились после запуска сервера (вызов {tool})",
        "en": "the engine sources of {loaded} changed on disk after the server started "
              "(call {tool})",
    },
    "mcplog.stale.plugins": {
        "ru": "надстройки на диске сменились после запуска сервера: {changes} (вызов {tool}); "
              "инструменты отвечают с предупреждением до перезапуска",
        "en": "the plugins on disk changed after the server started: {changes} (call {tool}); "
              "the tools answer with a warning until a restart",
    },
    "mcplog.stale.data": {
        "ru": "данные платформы на диске изменились после запуска сервера: {changes} (вызов "
              "{tool}); инструменты отвечают отказом до перезапуска",
        "en": "the platform data on disk changed after the server started: {changes} (call "
              "{tool}); the tools refuse until a restart",
    },
    "mcplog.stale.error": {"ru": "ошибка: {error}", "en": "error: {error}"},
    # Written by the supervisor (xbsl/mcp_supervisor.py) when it retires a worker.
    "mcplog.restart": {
        "ru": "супервизор заменяет процесс сервера {target}: {cause}",
        "en": "the supervisor replaces the server process {target}: {cause}",
    },
    "mcplog.restart.version": {
        "ru": "движок на диске {loaded} -> {on_disk}",
        "en": "the engine on disk {loaded} -> {on_disk}",
    },
    "mcplog.restart.sources": {
        "ru": "исходники движка на диске изменились",
        "en": "the engine sources on disk changed",
    },
    "mcplog.restart.plugins": {
        "ru": "надстройки на диске сменились",
        "en": "the plugins on disk changed",
    },
    "mcplog.restart.data": {
        "ru": "данные платформы на диске изменились",
        "en": "the platform data on disk changed",
    },
    "mcplog.restart.exited": {
        "ru": "процесс завершился с кодом {code}",
        "en": "the process ended with code {code}",
    },
    "mcplog.protocol": {
        "ru": "новый процесс сервера {target} согласовал версию протокола {worker}, а клиенту в "
              "начале сессии ответили {client}: клиент продолжает говорить по {client}",
        "en": "the new server process {target} agreed on protocol version {worker}, while the "
              "client was answered {client} at the start of its session: the client goes on "
              "speaking {client}",
    },
    "mcplog.unknown": {"ru": "событие {event}", "en": "event {event}"},
    "cli.help.commands.extract": {
        "ru": "сгенерировать данные о языке из дистрибутива Элемента (--dist)",
        "en": "generate the language data from an Element distribution (--dist)",
    },
    "cli.help.commands.data-diff": {
        "ru": "сравнить две версии данных: что изменилось в платформе",
        "en": "compare two data versions: what changed in the platform",
    },
    "cli.help.commands.translate": {
        "ru": "перевести исходники проекта на английские написания",
        "en": "translate the project sources into English spellings",
    },
    "cli.help.commands.scaffold-header": {
        "ru": "создание метаданных (создание и правка исходников):",
        "en": "metadata scaffolding (create and edit sources):",
    },
    "cli.help.commands.footer": {
        "ru": "Опции команды: xbsl <команда> --help. Опции выше относятся к режиму проверки.",
        "en": "Command options: xbsl <command> --help. The options above apply to the check mode.",
    },
    # -- help: the lsp and web servers (their own entry points, xbsl-lsp / xbsl-web) --
    "cli.help.lsp.description": {
        "ru": "LSP-сервер xbsl (stdio)",
        "en": "The xbsl LSP server (stdio)",
    },
    "cli.help.lsp.project-root": {
        "ru": "корень исходников (абсолютный или относительно рабочей папки)",
        "en": "the source root (absolute or relative to the workspace folder)",
    },
    "cli.help.lsp.select": {
        "ru": "только эти правила (через запятую)",
        "en": "these rules only (comma-separated)",
    },
    "cli.help.lsp.ignore": {
        "ru": "исключить правила (через запятую)",
        "en": "exclude these rules (comma-separated)",
    },
    "cli.help.lsp.enable": {
        "ru": "включить правила поверх набора по умолчанию",
        "en": "enable rules on top of the default set",
    },
    "cli.help.lsp.other-system": {
        "ru": "другие системы, которые проект называет в комментариях, через запятую "
              "(для comment/unknown-name)",
        "en": "other systems the project names in its comments, comma-separated "
              "(for comment/unknown-name)",
    },
    "cli.help.lsp.as-ci": {
        "ru": "судить тем же набором правил, что и задача CI проекта: ключи --select/--ignore/"
              "--enable и список принятых замечаний берутся из команды xbsl в файле конвейера "
              "(файл можно назвать явно); файла конвейера нет – остаётся набор настроек, "
              "причина пишется в stderr",
        "en": "judge by the rule set the project's CI job runs: the --select/--ignore/--enable "
              "flags and the baseline come from the xbsl command of the pipeline file "
              "(the file can be named); with no pipeline file the settings' set stands and the "
              "reason goes to stderr",
    },
    "cli.help.lsp.as-ci-job": {
        "ru": "какую задачу файла CI брать (включает --as-ci); имя можно назвать частью",
        "en": "which job of the CI file to take (implies --as-ci); a part of the name is enough",
    },
    "cli.help.lsp.baseline": {
        "ru": "файл принятых замечаний (абсолютный или относительно рабочей папки) – "
              "перечисленные там находки гасятся; отсутствующий файл не ошибка, он появится с "
              "первым исключением",
        "en": "the baseline file (absolute or relative to the workspace folder) – the findings "
              "listed there are suppressed; a missing file is not an error, it appears with the "
              "first exclusion",
    },
    "cli.help.lsp.templates": {
        "ru": "файл шаблонов кода (абсолютный или относительно рабочей папки) – "
              "дополняет встроенный набор, одноимённые шаблоны замещает",
        "en": "the code templates file (absolute or relative to the workspace folder) – it "
              "extends the builtin set and replaces templates of the same name",
    },
    "cli.help.lsp.data-dir": {
        "ru": "корень данных Элемента (папка с index.json)",
        "en": "the Element data root (the folder with index.json)",
    },
    "cli.help.lsp.lang": {
        "ru": "язык текста замечаний",
        "en": "the language of the diagnostics text",
    },
    "cli.help.web.description": {
        "ru": "Веб-интерфейс линтера XBSL",
        "en": "The XBSL linter web interface",
    },
    "cli.help.web.host": {
        "ru": "адрес (по умолчанию 127.0.0.1)",
        "en": "the address (default 127.0.0.1)",
    },
    "cli.help.web.port": {
        "ru": "порт (по умолчанию 8771)",
        "en": "the port (default 8771)",
    },
    "cli.help.mcp.description": {
        "ru": "MCP-сервер xbsl (stdio): линт, документация Элемента и создание метаданных "
              "как инструменты агента.",
        "en": "The xbsl MCP server (stdio): linting, the Element documentation and metadata "
              "scaffolding as agent tools.",
    },
    "cli.help.mcp.epilog": {
        "ru": "Флагов нет: сервер запускается без параметров и общается по stdio.\n"
              "Язык замечаний – переменная XBSL_LANG (иначе локаль системы, иначе ru).\n"
              "xbsl-mcp запускает этот сервер за супервизором, и сессия переживает обновление "
              "движка.\n"
              "Регистрация в Claude Code: claude mcp add xbsl -- xbsl-mcp",
        "en": "No flags: the server starts without parameters and talks over stdio.\n"
              "The diagnostics language follows XBSL_LANG (then the system locale, then ru).\n"
              "xbsl-mcp runs this server behind a supervisor, so the session outlives an update "
              "of the engine.\n"
              "Registration in Claude Code: claude mcp add xbsl -- xbsl-mcp",
    },
    # -- the supervisor of the MCP server (mcp_supervisor.py) --
    "cli.help.mcp-supervisor.description": {
        "ru": "Сервер MCP xbsl (stdio) за супервизором: супервизор держит соединение клиента, "
              "запускает сервер рабочим процессом и заменяет этот процесс, когда движок на "
              "диске сменился, поэтому сессия переживает обновление.",
        "en": "The xbsl MCP server (stdio) behind a supervisor: the supervisor keeps the "
              "client's connection, runs the server as a worker process and replaces that "
              "process when the engine on disk changes, so a session outlives an update.",
    },
    "cli.help.mcp-supervisor.epilog": {
        "ru": "Рабочий процесс – python -m xbsl.mcp_server того же интерпретатора; другую "
              "команду можно назвать после --.\n"
              "Регистрация в Claude Code: claude mcp add xbsl -- xbsl-mcp",
        "en": "The worker process is python -m xbsl.mcp_server on the same interpreter; "
              "another command can be named after --.\n"
              "Registration in Claude Code: claude mcp add xbsl -- xbsl-mcp",
    },
    "cli.help.mcp-supervisor.no-supervisor": {
        "ru": "запустить сам сервер в этом процессе, без супервизора (сессия не переживет "
              "обновление движка)",
        "en": "run the server itself in this process, without the supervisor (the session "
              "does not outlive an update of the engine)",
    },
    "supervisor.worker-ended": {
        "ru": "Процесс сервера MCP xbsl завершился во время вызова (код выхода {code}), "
              "следующий вызов получит новый процесс. Успел ли вызов что-то изменить, "
              "неизвестно: проверьте, прежде чем повторять его",
        "en": "The xbsl MCP server process ended during the call (exit code {code}), and the "
              "next call gets a new process. Whether the call changed anything before that is "
              "unknown: check before repeating it",
    },
    "supervisor.start-failed": {
        "ru": "Не удалось запустить процесс сервера MCP xbsl ({error}), следующий вызов "
              "попробует снова",
        "en": "The xbsl MCP server process could not be started ({error}), and the next call "
              "tries again",
    },
    # -- help: self-update, templates and scaffolding sub-parsers (cli.py) --
    # These take no --lang; the language comes from XBSL_LANG / locale via current_lang().
    # XBSL identifiers stay Russian (they are the actual spellings); literal braces are doubled.
    "cli.help.selfupdate-version": {
        "ru": "целевая версия (по умолчанию – последняя с PyPI)",
        "en": "target version (default: the latest from PyPI)",
    },
    "cli.help.selfupdate-stop": {
        "ru": "снять серверы, держащие установку (LSP-сервер редактора, MCP-сессии), и "
              "обновиться. Идущие команды xbsl других сессий называются по pid и не трогаются; "
              "со значением all снимаются и они, и такая команда обрывается без результата. "
              "Без флага держатели только называются",
        "en": "stop the servers holding the installation (the editor's LSP server, MCP "
              "sessions) and update. Running xbsl commands of other sessions are named by pid "
              "and left alone; with the value all they are stopped too, and such a command "
              "ends without a result. Without the flag the holders are only named",
    },
    # -- self-update (selfupdate.py): everything the command says to the user --
    "selfupdate.editable": {
        "ru": "пакет импортируется из {site} – это editable-установка из репозитория; "
              "обновляйте её через git (pip install -e не требуется повторно)",
        "en": "the package is imported from {site} – an editable install from a repository; "
              "update it with git (no need to repeat pip install -e)",
    },
    "selfupdate.no-version": {
        "ru": "версия не найдена на PyPI",
        "en": "no such version on PyPI",
    },
    "selfupdate.pypi-status": {
        "ru": "PyPI ответил {status}",
        "en": "PyPI answered {status}",
    },
    "selfupdate.pypi-unreachable": {
        "ru": "не удалось обратиться к PyPI: {error}",
        "en": "could not reach PyPI: {error}",
    },
    "selfupdate.no-wheel": {
        "ru": "на PyPI нет подходящего колеса xbsl",
        "en": "PyPI has no suitable xbsl wheel",
    },
    "selfupdate.up-to-date": {
        "ru": "уже актуально: xbsl {version}",
        "en": "already current: xbsl {version}",
    },
    "selfupdate.sources-differ": {
        "ru": "источники PyPI расходятся: {sources}. Беру {version}: списки выпусков догоняют "
              "новую версию за несколько минут",
        "en": "the PyPI sources disagree: {sources}. Taking {version}: the release listings "
              "catch up with a new version within minutes",
    },
    "selfupdate.source.simple": {
        "ru": "простой индекс называет последней {version}",
        "en": "the simple index names {version} as the latest",
    },
    "selfupdate.source.summary": {
        "ru": "сводный JSON – {version}",
        "en": "the JSON summary names {version}",
    },
    "selfupdate.source.page": {
        "ru": "страница версии {version} уже опубликована",
        "en": "the page of version {version} is already published",
    },
    "selfupdate.newer-installed": {
        "ru": "установлена xbsl {installed}, а PyPI пока называет последней {latest}: списки "
              "выпусков еще не догнали новую версию. Ничего не меняю",
        "en": "xbsl {installed} is installed, while PyPI still names {latest} as the latest: "
              "the release listings have not caught up with the new version yet. Nothing "
              "changed",
    },
    "selfupdate.kind.native": {"ru": "нативное", "en": "native"},
    "selfupdate.kind.portable": {"ru": "переносимое", "en": "portable"},
    "selfupdate.native-missing": {
        "ru": "внимание: установка нативная, но колеса под эту платформу нет – ставится "
              "переносимое, разбор исходников станет заметно медленнее",
        "en": "note: the installation is native, but there is no wheel for this platform – "
              "the portable one is used and parsing gets noticeably slower",
    },
    "selfupdate.native-restored": {
        "ru": "установка была переносимой, а под эту платформу есть нативное колесо – "
              "ставится оно, разбор исходников ускорится",
        "en": "the installation was portable, but a native wheel exists for this platform – "
              "it is used and parsing gets faster",
    },
    "selfupdate.downloading": {
        "ru": "скачиваю xbsl {version} с PyPI ({kind} колесо)...",
        "en": "downloading xbsl {version} from PyPI ({kind} wheel)...",
    },
    "selfupdate.download-failed": {
        "ru": "не удалось скачать колесо: {error}",
        "en": "could not download the wheel: {error}",
    },
    "selfupdate.extracting": {
        "ru": "распаковываю в {site}...",
        "en": "extracting into {site}...",
    },
    "selfupdate.busy": {
        "ru": "установку сейчас не заменить – файлы заняты ({error}). {holders}. "
              "Прежняя установка НЕ ТРОНУТА и работает",
        "en": "the installation cannot be replaced right now – files are held ({error}). "
              "{holders}. The previous installation is UNTOUCHED and working",
    },
    "selfupdate.holders": {
        "ru": "Держат установку серверы: {list}",
        "en": "Servers holding the installation: {list}",
    },
    "selfupdate.holders-commands": {
        "ru": "Идут команды: {list}",
        "en": "Commands are running: {list}",
    },
    "selfupdate.holders-unknown": {
        "ru": "Определить держателей не удалось; обычно это LSP-сервер открытого редактора "
              "и MCP-сессии агента",
        "en": "Could not tell which processes hold it; usually the open editor's LSP server "
              "and the agent's MCP sessions",
    },
    "selfupdate.advice-servers": {
        "ru": "Закройте их и повторите, либо запустите с --stop-holders",
        "en": "Close them and repeat, or run with --stop-holders",
    },
    "selfupdate.advice-close": {
        "ru": "Закройте их и повторите",
        "en": "Close them and repeat",
    },
    "selfupdate.advice-commands": {
        "ru": "Это чужая работа, и --stop-holders ее не трогает: дождитесь конца команд и "
              "повторите. Ключ --stop-holders=all снимет и их, но такая команда оборвется без "
              "результата",
        "en": "That is someone else's work, and --stop-holders leaves it alone: wait for the "
              "commands to finish and repeat. --stop-holders=all stops them as well, and such "
              "a command ends without a result",
    },
    "selfupdate.server-stopped": {
        "ru": "остановлен сервер: {process}",
        "en": "stopped the server: {process}",
    },
    "selfupdate.command-stopped": {
        "ru": "остановлена команда: {process}",
        "en": "stopped the command: {process}",
    },
    "selfupdate.stop-failed": {
        "ru": "не удалось остановить {process}: {error}",
        "en": "could not stop {process}: {error}",
    },
    "selfupdate.command-spared": {
        "ru": "не трогаю идущую команду: {process}",
        "en": "leaving a running command alone: {process}",
    },
    "selfupdate.process": {"ru": "процесс", "en": "process"},
    "selfupdate.extract-failed": {
        "ru": "распаковка не удалась ({error}); прежняя установка возвращена на место",
        "en": "extraction failed ({error}); the previous installation is back in place",
    },
    "selfupdate.unverified": {
        "ru": "новая установка не проверилась ({reason}); возвращена прежняя версия {version}",
        "en": "the new installation did not verify ({reason}); the previous version {version} is back",
    },
    "selfupdate.reason.version": {
        "ru": "импорт отдал {version}",
        "en": "the import answered {version}",
    },
    "selfupdate.reason.no-import": {
        "ru": "пакет не импортируется",
        "en": "the package does not import",
    },
    "selfupdate.done": {
        "ru": "готово: xbsl {old} -> {new} ({kind} колесо), импорт проверен отдельным "
              "процессом. Перезапустите долгоживущие процессы (LSP-сервер редактора, "
              "MCP-сессии) – они продолжают работать на старом коде.",
        "en": "done: xbsl {old} -> {new} ({kind} wheel), the import verified in a separate "
              "process. Restart the long-lived processes (the editor's LSP server, MCP "
              "sessions) – they keep running the old code.",
    },
    "selfupdate.pipx-updated": {
        "ru": "обновлён pipx_metadata.json",
        "en": "pipx_metadata.json updated",
    },
    "cli.help.tpl.list-format": {
        "ru": "формат вывода: text (по умолчанию) или json",
        "en": "output format: text (default) or json",
    },
    "cli.help.tpl.description": {
        "ru": "шаблоны кода: встроенный набор и файл пользователя (формат выгрузки EDT)",
        "en": "code templates: the builtin set and the user's file (EDT export format)",
    },
    "cli.help.tpl.list": {
        "ru": "перечислить шаблоны (встроенные и пользовательские)",
        "en": "list templates (builtin and user)",
    },
    "cli.help.tpl.export": {
        "ru": "выгрузить шаблоны в файл формата EDT",
        "en": "export templates to an EDT-format file",
    },
    "cli.help.tpl.export-output": {
        "ru": "куда писать выгрузку",
        "en": "where to write the export",
    },
    "cli.help.tpl.export-custom-only": {
        "ru": "только шаблоны пользователя, без встроенных",
        "en": "user templates only, without the builtin ones",
    },
    "cli.help.tpl.import": {
        "ru": "влить выгрузку в файл шаблонов пользователя",
        "en": "merge an export into the user's templates file",
    },
    "cli.help.tpl.import-source": {
        "ru": "выгрузка (наша или из 1С:EDT)",
        "en": "an export (ours or from 1C:EDT)",
    },
    "cli.help.tpl.save": {
        "ru": "заменить файл шаблонов пользователя (конверт JSON из stdin)",
        "en": "replace the user's templates file (a JSON envelope from stdin)",
    },
    "cli.help.tpl.file": {
        "ru": "файл шаблонов пользователя (по умолчанию {path}); "
              "дополняет встроенный набор, одноимённые шаблоны замещает",
        "en": "the user's templates file (default {path}); "
              "it extends the builtin set and overrides same-named templates",
    },
    "cli.help.scaf.description": {
        "ru": "Создание метаданных 1С:Элемент (вывод – JSON)",
        "en": "1C:Element metadata scaffolding (output – JSON)",
    },
    "cli.help.scaf.new-project": {
        "ru": "создать проект: Проект.yaml + Проект.xbsl + подсистема; см. также add-subsystem и "
              "new-object – чем наполняется новый проект",
        "en": "create a project: Project.yaml + Project.xbsl + a subsystem; see also "
              "add-subsystem and new-object, which fill the new project",
    },
    # -- scaffolding positionals and flags --
    "cli.help.scaf.arg.project-root": {
        "ru": "корень проекта – каталог с Проект.yaml (обычно .)",
        "en": "the project root – the folder with Project.yaml (usually .)",
    },
    "cli.help.scaf.arg.form-yaml": {
        "ru": "yaml формы",
        "en": "the form yaml",
    },
    "cli.help.scaf.arg.object-name": {
        "ru": "имя объекта в проекте",
        "en": "the object name in the project",
    },
    "cli.help.scaf.np-root": {
        "ru": "каталог, в котором появится пара поставщик/имя (обычно .)",
        "en": "the directory where the vendor/name pair will appear (usually .)",
    },
    "cli.help.scaf.np-vendor": {
        "ru": "поставщик – первая часть пространства имён проекта",
        "en": "the vendor – the first part of the project namespace",
    },
    "cli.help.scaf.np-name": {
        "ru": "имя проекта; так же называется его каталог",
        "en": "the project name; its folder takes the same name",
    },
    "cli.help.scaf.np-representation": {
        "ru": "представление проекта в интерфейсе (по умолчанию – имя)",
        "en": "the project presentation in the interface (defaults to the name)",
    },
    "cli.help.scaf.np-version": {
        "ru": "версия проекта, три числа (по умолчанию 1.0.0)",
        "en": "the project version, three numbers (default 1.0.0)",
    },
    "cli.help.scaf.np-compatibility": {
        "ru": "версия платформы, с которой совместим проект (по умолчанию 9.0)",
        "en": "the platform version the project is compatible with (default 9.0)",
    },
    "cli.help.scaf.np-subsystem": {
        "ru": "имя первой подсистемы (по умолчанию Основное)",
        "en": "the name of the first subsystem (default Main)",
    },
    "cli.help.scaf.np-library": {
        "ru": "создать библиотеку (ВидПроекта: Библиотека), а не приложение",
        "en": "create a library (ProjectKind: Library) rather than an application",
    },
    "cli.help.scaf.no-directory": {
        "ru": "каталог подсистемы, в котором создать объект",
        "en": "the subsystem folder to create the object in",
    },
    "cli.help.scaf.no-kind": {
        "ru": "вид объекта на языке проекта: Справочник, Документ, ВиртуальнаяТаблица, ...; "
              "неизвестный вид перечислит доступные",
        "en": "the object kind in the project language: Catalog, Document, "
              "VirtualTable, ...; an unknown kind lists what is available",
    },
    "cli.help.scaf.no-name": {
        "ru": "имя объекта",
        "en": "the object name",
    },
    "cli.help.scaf.no-scope": {
        "ru": "область видимости; по умолчанию платформенная ВПодсистеме",
        "en": "the visibility scope; the platform default is InSubsystem",
    },
    "cli.help.scaf.no-environment": {
        "ru": "окружение – для ОбщийМодуль и Структура",
        "en": "the environment – for CommonModule and Structure",
    },
    "cli.help.scaf.no-access": {
        "ru": "способ доступа, русским или английским именем (РазрешеноВсем или PermitEveryone): "
              "у HttpСервис пишется в Разрешения.Вызов, у объектов данных – "
              "в Разрешения.ПоУмолчанию (отдельные права ставит set-access)",
        "en": "the access method, in either language (e.g. PermitEveryone): for HttpService "
              "it goes to Permissions.Call, for data objects to Permissions.Default (individual "
              "rights are set by set-access)",
    },
    "cli.help.scaf.af-yaml": {
        "ru": "yaml объекта, в который добавить поле",
        "en": "the yaml of the object to add the field to",
    },
    "cli.help.scaf.af-name": {
        "ru": "имя поля",
        "en": "the field name",
    },
    "cli.help.scaf.af-type": {
        "ru": "тип поля (по умолчанию Строка, у события компонента СобытиеКомпонента; "
              "у стандартного реквизита – тип его класса); у вида строка или шаблон – текст "
              "на языке по умолчанию, без него текстом становится сам ключ",
        "en": "the field type (default String, ComponentEvent for a component event; "
              "a standard attribute takes its class default); for the kind строка or шаблон "
              "the text in the default language, the key itself when omitted",
    },
    "cli.help.scaf.af-doc": {
        "ru": "описание поля – документирующий комментарий: строки ## в начале элемента, "
              "которые среда разработки показывает и сохраняет",
        "en": "the field description – its documentation comment: the ## lines at the head of "
              "the item, which the development environment shows and keeps",
    },
    "cli.help.scaf.ar-yaml": {
        "ru": "yaml HttpСервис, в который добавить маршруты",
        "en": "the yaml of the HttpService to add the routes to",
    },
    "cli.help.scaf.ar-routes": {
        "ru": 'маршруты через запятую: "DELETE /{{id}}, GET /health"',
        "en": 'the routes, comma-separated: "DELETE /{{id}}, GET /health"',
    },
    "cli.help.scaf.am-module": {
        "ru": "модуль .xbsl, в который добавить метод",
        "en": "the .xbsl module to add the method to",
    },
    "cli.help.scaf.am-name": {
        "ru": "имя метода",
        "en": "the method name",
    },
    "cli.help.scaf.af2-name": {
        "ru": "имя объекта, для которого создать формы",
        "en": "the object to create the forms for",
    },
    "cli.help.scaf.af2-overwrite": {
        "ru": "перезаписать формы, если они уже созданы",
        "en": "overwrite the forms if they already exist",
    },
    "cli.help.scaf.as-parent": {
        "ru": "каталог, внутри которого создать подсистему",
        "en": "the folder to create the subsystem inside",
    },
    "cli.help.scaf.as-name": {
        "ru": "имя подсистемы",
        "en": "the subsystem name",
    },
    "cli.help.scaf.as-representation": {
        "ru": "представление подсистемы в интерфейсе",
        "en": "the subsystem presentation in the interface",
    },
    "cli.help.scaf.as-no-auto-interface": {
        "ru": "не включать подсистему в автоинтерфейс",
        "en": "keep the subsystem out of the auto-interface",
    },
    "cli.help.scaf.ro-old": {
        "ru": "текущее имя объекта",
        "en": "the object's current name",
    },
    "cli.help.scaf.ro-new": {
        "ru": "новое имя – переименуются и файлы, и ссылки по проекту",
        "en": "the new name – both the files and the project-wide references are renamed",
    },
    "cli.help.scaf.meta.form-op": {
        "ru": "операция",
        "en": "operation",
    },
    "cli.help.scaf.new-object": {
        "ru": "создать объект конфигурации (yaml + модуль по виду); см. также add-field – его "
              "реквизиты, add-form – его формы",
        "en": "create a configuration object (yaml + a module by kind); see also add-field for "
              "its items and add-form for its forms",
    },
    "cli.help.scaf.new-object-routes": {
        "ru": 'маршруты HttpСервис: "GET /, POST /, GET /{{id}}"',
        "en": 'HttpService routes: "GET /, POST /, GET /{{id}}"',
    },
    "cli.help.scaf.new-object-report": {
        "ru": "описание отчёта (JSON: source, rows, columns, measures)",
        "en": "report description (JSON: source, rows, columns, measures)",
    },
    "cli.help.scaf.add-field": {
        "ru": "добавить элемент в секцию объекта: реквизит, измерение, табличную часть и "
              "другие (виды перечислены у field_kind); см. также set-field-property – "
              "свойства уже существующего элемента, set-localization – тексты строки "
              "ЛокализованныеСтроки по языкам",
        "en": "add an item to a section of an object: an attribute, a dimension, a tabular "
              "section and more (field_kind lists the kinds); see also set-field-property for "
              "an item that already exists and set-localization for the texts of a "
              "LocalizedStrings string per language",
    },
    "cli.help.scaf.add-field-tabular": {
        "ru": "имя табличной части (реквизит добавляется в неё)",
        "en": "tabular section name (the attribute is added into it)",
    },
    "cli.help.scaf.add-route": {
        "ru": "добавить маршруты в существующий HttpСервис; см. также new-object --routes – "
              "маршруты сразу при создании сервиса",
        "en": "add routes to an existing HttpService; see also new-object --routes, which takes "
              "the routes at creation time",
    },
    "cli.help.scaf.field-prop": {
        "ru": "свойство элемента (можно повторять): ЗначениеПоУмолчанию=https://example.com, "
              "Представление=Адрес сервиса; вложенный блок – ключом через точку: "
              "Автонумерация.Префикс=ЗА",
        "en": "an item property (repeatable): DefaultValue=https://example.com, "
              "Presentation=Service address; a nested block by a dotted key: "
              "Autonumbering.Prefix=RQ",
    },
    "cli.help.scaf.set-field-property": {
        "ru": "задать свойства существующего элемента секции (константы, реквизита, свойства "
              "или события компонента ...); см. также add-field – добавить элемент, "
              "rename-object – переименование",
        "en": "set properties of an existing section item (a constant, an attribute, a property "
              "or an event of a component ...); see also add-field to add one and rename-object "
              "to rename it",
    },
    "cli.help.scaf.sfp-name": {
        "ru": "имя элемента в секции",
        "en": "the name of the item in the section",
    },
    "cli.help.scaf.sfp-yaml": {
        "ru": "yaml объекта, элементу которого задаются свойства",
        "en": "the yaml of the object whose item gets the properties",
    },
    "cli.help.scaf.sfp-tabular": {
        "ru": "имя табличной части, в которой лежит реквизит",
        "en": "tabular section name (the attribute is in it)",
    },
    "cli.help.scaf.no-presentation": {
        "ru": "заголовок элемента: пишется туда, где его держит вид – в Представление или, у "
              "справочника, документа, регистра, набора констант и обработки, в раздел "
              "Интерфейс; у справочника, документа, регистра и периодического набора констант "
              "это заголовок списка, а заголовок объекта задает --object-presentation, "
              "заголовок записи регистра сведений и периодического набора – "
              "--record-presentation (без заголовка первый же линт дает naming/presentation)",
        "en": "the element caption: written where the kind keeps it - into Presentation or, "
              "for a catalog, a document, a register, a constants set and a processing, into "
              "the Interface section; for a catalog, a document, a register and a periodic "
              "constants set it is the list caption, and --object-presentation gives the object "
              "one, --record-presentation the record one of an information register or a "
              "periodic set (without a caption the very first lint answers naming/presentation)",
    },
    "cli.help.scaf.no-object-presentation": {
        "ru": "заголовок объекта в единственном числе: пишется в Интерфейс.Объект.Представление "
              "справочника, документа, плана обмена и хранилища настроек, другой вид его не "
              "принимает; вместе с --presentation новый объект проходит naming/presentation",
        "en": "the object caption in the singular: written into Interface.Object.Presentation "
              "of a catalog, a document, an exchange plan and a settings storage, any other "
              "kind refuses it; with --presentation the new object passes naming/presentation",
    },
    "cli.help.scaf.no-record-presentation": {
        "ru": "заголовок записи в единственном числе: пишется в Интерфейс.Запись.Представление "
              "регистра сведений и периодического набора констант, другой вид его не принимает "
              "(у непериодического набора заголовок записи пишет --presentation); вместе с "
              "--presentation новый регистр или набор проходит naming/presentation",
        "en": "the record caption in the singular: written into Interface.Record.Presentation "
              "of an information register or a periodic constants set, any other kind refuses "
              "it (the record caption of a set that is not periodic is what --presentation "
              "writes); with --presentation the new register or set passes naming/presentation",
    },
    "cli.help.scaf.no-periodicity": {
        "ru": "периодичность набора констант: День, Месяц, Квартал или Год (Непериодический – "
              "значение по умолчанию); у периодического набора есть список, поэтому "
              "--presentation пишет заголовок списка, а --record-presentation – заголовок "
              "записи; другой вид параметр не принимает",
        "en": "the periodicity of a constants set: Day, Month, Quarter or Year (NonPeriodic is "
              "the default); a periodic set has a list, so --presentation writes the list "
              "caption and --record-presentation the record one; any other kind refuses it",
    },
    "cli.help.scaf.no-base": {
        "ru": "базовый тип компонента интерфейса (Группа, ФормаОбъекта<Товар.Объект>); "
              "только для вида КомпонентИнтерфейса",
        "en": "the base type of an interface component (Group, ObjectForm<Goods.Object>); "
              "the InterfaceComponent kind only",
    },
    "cli.help.scaf.add-localization": {
        "ru": "добавить файл перевода (секция Локализация) в элемент ЛокализованныеСтроки; см. "
              "также set-localization – текст строки сразу во всех языках",
        "en": "add a translation file (the Localization section) to a LocalizedStrings element; "
              "see also set-localization, which writes the text of a string into every language",
    },
    "cli.help.scaf.al-yaml": {
        "ru": "yaml элемента ЛокализованныеСтроки",
        "en": "the yaml of the LocalizedStrings element",
    },
    "cli.help.scaf.al-language": {
        "ru": "язык перевода: название на любом языке проекта (Вьетнамский, Vietnamese) или код "
              "папки (Vi); языки и нужный им режим совместимости берутся из данных платформы",
        "en": "the translation language: its name in either project language (Vietnamese) or "
              "the folder code (Vi); the languages and the compatibility mode each one needs "
              "come from the platform data",
    },
    "cli.help.scaf.set-localization": {
        "ru": "записать строку локализации во все языки сразу: в элемент и в его переводы; см. "
              "также add-localization – добавить язык, add-field – завести саму строку",
        "en": "write one localized string into every language at once: the element and its "
              "translations; see also add-localization for a language and add-field for the "
              "string itself",
    },
    "cli.help.scaf.sl-name": {
        "ru": "ключ строки локализации (одно слово)",
        "en": "the key of the localized string (one word)",
    },
    "cli.help.scaf.sl-value": {
        "ru": "текст на языке: --value Русский=Текст --value En=Text (можно несколько раз)",
        "en": "the text in one language: --value Russian=Text --value En=Text (repeatable)",
    },
    "cli.help.scaf.sl-section": {
        "ru": "секция: Строки или Шаблоны (по умолчанию – та, где ключ уже есть, иначе Строки)",
        "en": "the section: Strings or Templates (default - the one the key already lives in,"
              " else Strings)",
    },
    "cli.help.scaf.sl-entries-file": {
        "ru": "пакет ключей из файла JSON или YAML: {{Ключ: {{Язык: Текст}}}}; сочетается с "
              "name и с --entry",
        "en": "many keys from a JSON or YAML file: {{Key: {{Language: Text}}}}; combines with"
              " name and with --entry",
    },
    "cli.help.scaf.sl-entry": {
        "ru": 'ещё один ключ пакета: --entry Заголовок={{"Русский":"Текст"}} (можно несколько '
              "раз, сочетается с name и с --entries-file)",
        "en": 'one more key of the batch: --entry Title={{"English":"Text"}} (repeatable,'
              " combines with name and with --entries-file)",
    },
    "cli.help.scaf.sl-full-text": {
        "ru": "с --dry-run: добавить полный текст изменённых файлов к сводке по ключам",
        "en": "with --dry-run: add the full text of the changed files next to the per-key"
              " summary",
    },
    "cli.help.scaf.sl-dry-run": {
        "ru": "показать сводку по ключам (язык, файл, прежнее и новое значение), ничего не "
              "записывая; --full-text добавляет и полный текст файлов",
        "en": "show the per-key summary (language, file, the value before and after) without"
              " writing anything; --full-text adds the full text of the files too",
    },
    "cli.help.scaf.localization-info": {
        "ru": "языки и переводы элемента ЛокализованныеСтроки (кандидаты для add-localization; "
              "тексты пишет set-localization)",
        "en": "the languages and translations of a LocalizedStrings element (candidates for "
              "add-localization; the texts are written by set-localization)",
    },
    "cli.help.scaf.add-method": {
        "ru": "добавить метод в модуль .xbsl, не разрывая аннотации; см. также form-handlers – "
              "заготовка обработчика события компонента",
        "en": "add a method to an .xbsl module without breaking annotations; see also "
              "form-handlers for a stub bound to a component event",
    },
    "cli.help.scaf.add-method-params": {
        "ru": "список параметров как в сигнатуре",
        "en": "parameter list as in the signature",
    },
    "cli.help.scaf.add-method-returns": {
        "ru": "тип возвращаемого значения",
        "en": "return value type",
    },
    "cli.help.scaf.add-method-annotations": {
        "ru": "аннотации через пробел, например 'НаСервере ВПроекте'",
        "en": "annotations separated by spaces, e.g. 'OnServer InProject'",
    },
    "cli.help.scaf.add-method-after": {
        "ru": "вставить после этого метода",
        "en": "insert after this method",
    },
    "cli.help.scaf.add-method-before": {
        "ru": "вставить перед этим методом",
        "en": "insert before this method",
    },
    "cli.help.scaf.add-method-body": {
        "ru": "одна строка тела вместо заготовки // TODO",
        "en": "a one-line body instead of the // TODO stub",
    },
    "cli.help.scaf.add-form": {
        "ru": "создать формы объекта и зарегистрировать в Интерфейс; см. также form-tree – дерево "
              "созданной формы, form-handlers – её обработчики",
        "en": "create the object's forms and register them in Interface; see also form-tree for "
              "the tree of the new form and form-handlers for its handlers",
    },
    "cli.help.scaf.yaml-vs-name": {
        "ru": "yaml объекта (вместо --name)",
        "en": "the object's yaml (instead of --name)",
    },
    "cli.help.scaf.add-form-forms": {
        "ru": "подмножество object,list,list-cards,report,processing через запятую "
              "(list-cards – список карточками, вместо list; processing – форма обработки)",
        "en": "a subset object,list,list-cards,report,processing comma-separated "
              "(list-cards – a card list, instead of list; processing – a data processor form)",
    },
    "cli.help.scaf.add-form-card-min-width": {
        "ru": "ширина колонки сетки карточек (по умолчанию 400, с фото – 250)",
        "en": "card grid column width (default 400, 250 with a photo)",
    },
    "cli.help.scaf.add-form-card-placeholder": {
        "ru": 'выражение картинки-заглушки, напр. "Ресурс{{Аккаунт.svg}}.Ссылка"',
        "en": 'placeholder image expression, e.g. "Resource{{Аккаунт.svg}}.Link"',
    },
    "cli.help.scaf.add-subsystem": {
        "ru": "создать подсистему (папка + Подсистема.yaml); см. также new-object – объект "
              "создаётся в каталоге подсистемы",
        "en": "create a subsystem (a folder + Subsystem.yaml); see also new-object, which creates "
              "an object inside such a folder",
    },
    "cli.help.scaf.add-subsystem-uses": {
        "ru": "имена подсистем через запятую",
        "en": "subsystem names, comma-separated",
    },
    "cli.help.scaf.add-dependency": {
        "ru": "подключить библиотеку к проекту (секция Библиотеки Проект.yaml); см. также "
              "project-info – какие библиотеки уже подключены",
        "en": "attach a library to the project (the Libraries section of Project.yaml); see also "
              "project-info for the libraries already attached",
    },
    "cli.help.scaf.add-dependency-vendor": {
        "ru": "поставщик библиотеки",
        "en": "library vendor",
    },
    "cli.help.scaf.add-dependency-name": {
        "ru": "имя библиотеки",
        "en": "library name",
    },
    "cli.help.scaf.add-dependency-version": {
        "ru": "версия релиза библиотеки, например 2.0",
        "en": "library release version, e.g. 2.0",
    },
    "cli.help.scaf.add-dependency-path": {
        "ru": "Проект.yaml (при нескольких проектах под корнем)",
        "en": "Project.yaml (when there are several projects under the root)",
    },
    "cli.help.scaf.rename-object": {
        "ru": "переименовать объект (файлы, формы) и обновить ссылки по всему проекту; см. также "
              "delete-object – удалить объект целиком",
        "en": "rename an object (files, forms) and update references across the whole project; "
              "see also delete-object, which removes the same set of files",
    },
    "cli.help.scaf.rename-new-presentation": {
        "ru": "новое Представление/Заголовок (по умолчанию – новое имя)",
        "en": "new Presentation/Title (default: the new name)",
    },
    "cli.help.scaf.rename-old-presentation": {
        "ru": "старое представление (для замены в Заголовок/Представление)",
        "en": "the old presentation (to replace in Title/Presentation)",
    },
    "cli.help.scaf.rename-path": {
        "ru": "yaml объекта (при нескольких объектах с одним именем)",
        "en": "the object's yaml (when several objects share one name)",
    },
    "cli.help.scaf.move-object": {
        "ru": "перенести объект в другой каталог проекта – пакет подсистемы (новый каталог "
              "становится пакетом), её корень или другую подсистему; дописывает импорт нового "
              "пространства имён туда, где он теперь нужен, и переписывает полные имена; см. "
              "также rename-package – переименовать пакет",
        "en": "move an object into another folder of its project - a package of the subsystem (a "
              "new folder becomes a package), its root or another subsystem; adds the import of "
              "the new namespace where it is needed now and rewrites the full names; see also "
              "rename-package, which renames a package",
    },
    "cli.help.scaf.mo-yaml": {
        "ru": "yaml переносимого объекта; формы, модули и строка списка переносятся вместе с ним",
        "en": "the yaml of the object to move; its forms, modules and list row move along",
    },
    "cli.help.scaf.mo-target": {
        "ru": "каталог назначения – каталог подсистемы или пакета (несуществующий создаётся)",
        "en": "the target folder - a subsystem or a package folder (a missing one is created)",
    },
    "cli.help.scaf.rename-package": {
        "ru": "переименовать пакет подсистемы: каталог со всеми файлами и имена "
              "Подсистема::Пакет в импортах и полных именах по проекту; см. также move-object – "
              "перенести объект в пакет",
        "en": "rename a package of a subsystem: its folder with every file and the "
              "Subsystem::Package names in imports and full names across the project; see also "
              "move-object, which moves an object into a package",
    },
    "cli.help.scaf.rp-package": {
        "ru": "каталог пакета (внутри каталога подсистемы)",
        "en": "the package folder (inside a subsystem folder)",
    },
    "cli.help.scaf.rp-new": {
        "ru": "новое имя пакета – идентификатор",
        "en": "the new package name - an identifier",
    },
    "cli.help.scaf.move-resource": {
        "ru": "перенести файл ресурса или папку в другую папку того же каталога Ресурсы "
              "(несуществующая папка создаётся): ключи Ресурс{{...}} и значения свойств-картинок, "
              "которые указывают на перенесённые файлы, переписываются, обращения по строке "
              "перечисляются в заметках; см. также rename-resource-folder – переименовать папку",
        "en": "move a resource file or a folder into another folder of the same Resources folder "
              "(a missing folder is created): the Resource{{...}} keys and the image property "
              "values naming the moved files are rewritten, the lookups by a string are listed "
              "in the notes; see also rename-resource-folder, which renames a folder",
    },
    "cli.help.scaf.mr-path": {
        "ru": "файл ресурса или папка внутри каталога Ресурсы подсистемы или пакета",
        "en": "a resource file or a folder inside the Resources folder of a subsystem or a "
              "package",
    },
    "cli.help.scaf.mr-target": {
        "ru": "папка назначения в том же каталоге Ресурсы или сам этот каталог",
        "en": "the target folder in the same Resources folder, or that folder itself",
    },
    "cli.help.scaf.rename-resource-folder": {
        "ru": "переименовать папку внутри каталога Ресурсы: файлы переносятся, ключи Ресурс{{...}}, "
              "которые на них указывают, переписываются по проекту, обращения по строке "
              "перечисляются в заметках; см. также move-resource – перенести ресурс в папку, "
              "delete-resource-folder – удалить папку",
        "en": "rename a folder inside a Resources folder: the files move, the Resource{{...}} keys "
              "naming them are rewritten across the project, the lookups by a string are listed "
              "in the notes; see also move-resource, which moves a resource into a folder, and "
              "delete-resource-folder",
    },
    "cli.help.scaf.rrf-folder": {
        "ru": "папка внутри каталога Ресурсы подсистемы или пакета",
        "en": "a folder inside the Resources folder of a subsystem or a package",
    },
    "cli.help.scaf.rrf-new": {
        "ru": "новое имя папки – оно становится частью ключа ресурса",
        "en": "the new folder name - it becomes a part of the resource key",
    },
    "cli.help.scaf.delete-resource-folder": {
        "ru": "удалить папку внутри каталога Ресурсы со всеми файлами и перечислить ключи "
              "Ресурс{{...}} и обращения по строке, которые на них указывают; без --apply – только "
              "план; см. также rename-resource-folder – переименовать вместо удаления",
        "en": "delete a folder inside a Resources folder with every file and list the "
              "Resource{{...}} keys and the lookups by a string naming them; without --apply - the "
              "plan only; see also rename-resource-folder, which renames instead of removing",
    },
    "cli.help.scaf.delete-object": {
        "ru": "удалить объект целиком (пара yaml+xbsl, формы, строка списка) и перечислить "
              "оставшиеся упоминания; без --apply – только план; см. также rename-object – "
              "переименовать вместо удаления",
        "en": "delete an object whole (the yaml+xbsl pair, forms, the list row) and list the "
              "remaining mentions; without --apply - the plan only; see also rename-object, "
              "which renames instead of removing",
    },
    "cli.help.scaf.delete-apply": {
        "ru": "выполнить удаление (без флага печатается план: удаление необратимо)",
        "en": "perform the deletion (without the flag the plan is printed: deletion is "
              "irreversible)",
    },
    "cli.help.scaf.set-access": {
        "ru": "задать КонтрольДоступа.Разрешения объекта; см. также object-info – текущие права и "
              "их набор у этого вида",
        "en": "set the object's AccessControl.Permissions; see also object-info for the current "
              "rights and the set this kind has",
    },
    "cli.help.scaf.set-access-default": {
        "ru": "способ для права ПоУмолчанию, русским или английским именем "
              "(РазрешеноВсем или PermitEveryone)",
        "en": "the method for the Default right, in either language (e.g. PermitEveryone)",
    },
    "cli.help.scaf.set-access-permission": {
        "ru": "способ отдельного права (повторяемый), напр. Чтение=РазрешеноВсем или "
              "Read=PermitEveryone",
        "en": "the method for a single right (repeatable), in either language, e.g. "
              "Read=PermitEveryone",
    },
    "cli.help.scaf.set-access-calc-by": {
        "ru": "поля РасчетРазрешенийПо через запятую "
              "(обязательны для РазрешенияВычисляютсяДляКаждогоОбъекта)",
        "en": "ComputePermissionsBy fields, comma-separated "
              "(required for PermissionsComputedForEachObject)",
    },
    "cli.help.scaf.meta.right-method": {
        "ru": "ПРАВО=СПОСОБ",
        "en": "RIGHT=METHOD",
    },
    "cli.help.scaf.object-info": {
        "ru": "сводка объекта: реквизиты, ТЧ, формы, namespace",
        "en": "object summary: attributes, tabular sections, forms, namespace",
    },
    "cli.help.scaf.resource-references": {
        "ru": "найти места, которые называют файл ресурса или папку: ключи Ресурс{{...}}, значения "
              "свойств-картинок и обращения по строке; ответ – JSON с файлом, диапазоном и текстом "
              "строки каждого места; см. также move-resource – перенести ресурс с правкой ключей",
        "en": "find the places that name a resource file or a folder: Resource{{...}} keys, image "
              "property values and lookups by a string; the answer is JSON with the file, the "
              "range and the line of each place; see also move-resource, which moves a resource "
              "and rewrites its keys",
    },
    "cli.help.scaf.unused-resources": {
        "ru": "найти файлы в каталогах Ресурсы, до которых не дошли статические ссылки, "
              "ограниченные вычисляемые пути и ссылки из достигнутых JSON/CSS/HTML/SVG/JS; "
              "результат – кандидаты для проверки, команда ничего не удаляет",
        "en": "find files under Resources folders not reached by static references, bounded "
              "computed paths, or links from reached JSON/CSS/HTML/SVG/JS files; results are "
              "review candidates and the command deletes nothing",
    },
    "cli.help.scaf.unused-resources-protected": {
        "ru": "включить отдельно файлы, защищенные вычисляемыми и неопределенными путями",
        "en": "also return files protected by bounded dynamic or uncertain paths",
    },
    "cli.help.scaf.resource-references-limit": {
        "ru": "не более N мест в списке references; total считает все места, а hasMore: true "
              "и строка в stderr говорят, что список обрезан (по умолчанию 100, как у "
              "meta_resource_references)",
        "en": "list at most N places in references; total counts every place, and hasMore: "
              "true with a line on stderr says the list is cut (default: 100, as in "
              "meta_resource_references)",
    },
    "cli.resource-references-more": {
        "ru": "Список references обрезан: показано {shown} из {total}; весь список даст "
              "--limit {total}",
        "en": "The references list is cut: {shown} of {total} shown; --limit {total} lists "
              "them all",
    },
    "cli.help.scaf.unused-resources-limit": {
        "ru": "не более N записей в каждом возвращаемом списке; итоги всегда полные "
              "(по умолчанию 100)",
        "en": "return at most N items in each list; totals stay complete (default: 100)",
    },
    "cli.help.scaf.project-info": {
        "ru": "обзор исходников: проекты, подсистемы, объекты",
        "en": "sources overview: projects, subsystems, objects",
    },
    "cli.help.scaf.project-info-kind": {
        "ru": "только объекты этого вида",
        "en": "only the objects of this kind",
    },
    "cli.help.scaf.project-info-subsystem": {
        "ru": "только объекты этой подсистемы (с её пакетами)",
        "en": "only the objects of this subsystem (its packages included)",
    },
    "cli.help.scaf.project-info-package": {
        "ru": "только объекты этого пакета: путь под подсистемой или Подсистема::Пакет; "
              "вложенный пакет входит в тот, где лежит",
        "en": "only the objects of this package: the path under the subsystem or "
              "Subsystem::Package; a nested package belongs to the one it lies in",
    },
    "cli.help.scaf.project-info-project": {
        "ru": "обходить только проекты с этим именем (Имя или Поставщик::Имя) либо проект "
              "в этом каталоге – корень репозитория держит не один проект",
        "en": "walk only the projects of this name (Name or Vendor::Name) or the project in "
              "this folder – a repository root holds more than one project",
    },
    "cli.help.scaf.project-info-brief": {
        "ru": "без перечней объектов и пакетов: счётчики по видам и справочные разделы",
        "en": "no lists of objects and packages: the counts by kind and the reference sections",
    },
    "cli.help.scaf.project-info-reference": {
        "ru": "добавить справочные разделы (виды объектов, виды секций, методы доступа) – "
              "около 4 КБ, от исходников не зависят",
        "en": "add the reference sections (object kinds, section kinds, access methods) – "
              "about 4 KB, independent of the sources",
    },
    "cli.help.scaf.form-tree": {
        "ru": "дерево компонента интерфейса (узлы, слоты, свойства со спанами); см. также "
              "form-edit – правки узлов по их ид, form-handlers – их обработчики",
        "en": "interface component tree (nodes, slots, properties with spans); see also form-edit "
              "for edits by node id and form-handlers for their handlers",
    },
    "cli.help.scaf.form-tree-at": {
        "ru": "вместо дерева вернуть узел по смещению в файле (синхронизация курсора)",
        "en": "instead of the tree, return the node at a file offset (cursor sync)",
    },
    "cli.help.scaf.form-tree-node": {
        "ru": "поддерево этого узла вместо всей формы (путь из дерева или Имя компонента, "
              "единственное в форме)",
        "en": "the subtree of this node instead of the whole form (a path from the tree or "
              "a component Name unique in the form)",
    },
    "cli.help.scaf.form-tree-name": {
        "ru": "поддерево компонента с этим Имя; несколько совпадений приходят в \"roots\"",
        "en": "the subtree of the component with this Name; several matches come in \"roots\"",
    },
    "cli.help.scaf.form-tree-max-depth": {
        "ru": "сколько уровней раскрывать (0 – без предела); у обрезанного узла "
              "появляется childrenOmitted",
        "en": "how many levels to unfold (0 - no limit); a cut node gets childrenOmitted",
    },
    "cli.help.scaf.form-tree-no-properties": {
        "ru": "без записей свойств – только имена и идентификаторы плюс propertyCount",
        "en": "no property records - names and ids only, plus propertyCount",
    },
    "cli.help.scaf.form-tree-brief": {
        "ru": "скелет дерева: идентификатор, вид, тип, имя и слот узла – без спанов и свойств",
        "en": "the skeleton: id, kind, type, name and slot per node - no spans, no properties",
    },
    "cli.help.scaf.meta.node-id": {
        "ru": "УЗЕЛ",
        "en": "NODE",
    },
    "cli.help.scaf.meta.name": {
        "ru": "ИМЯ",
        "en": "NAME",
    },
    "cli.help.scaf.meta.levels": {
        "ru": "УРОВНЕЙ",
        "en": "LEVELS",
    },
    "cli.help.scaf.meta.offset": {
        "ru": "СМЕЩЕНИЕ",
        "en": "OFFSET",
    },
    "cli.help.scaf.form-edit": {
        "ru": "операция конструктора форм: точечная правка yaml компонента интерфейса. Узел "
              "задаётся путём из дерева или Имя компонента, если оно в форме одно; см. также "
              "form-tree – пути узлов, которыми адресуются правки",
        "en": "form-designer operation: a pinpoint edit of an interface component's yaml. A node "
              "is given by its path from the tree or by a component Name unique in the form; "
              "see also form-tree for the node paths the edits address",
    },
    "cli.help.scaf.fe-parent": {
        "ru": "узел-контейнер: путь или Имя компонента (insert/insert-fragment)",
        "en": "container node: a path or a component Name (insert/insert-fragment)",
    },
    "cli.help.scaf.fe-slot": {
        "ru": "слот детей: Содержимое, Страницы, Колонки, ... (insert/move)",
        "en": "children slot: Content, Pages, Columns, ... (insert/move)",
    },
    "cli.help.scaf.fe-type": {
        "ru": "Тип нового компонента (insert) или свойства (property-add)",
        "en": "Type of the new component (insert) or property (property-add)",
    },
    "cli.help.scaf.fe-name": {
        "ru": "Имя нового компонента (insert), обёртки (wrap) или свойства секции Свойства (property-*)",
        "en": "Name of the new component (insert), the wrapper (wrap) or a Properties-section property (property-*)",
    },
    "cli.help.scaf.fe-node": {
        "ru": "узел операции: путь или Имя компонента, единственное в форме "
              "(move/remove/wrap/unwrap/duplicate/rename/set-property/reset-property)",
        "en": "operation node: a path or a component Name unique in the form "
              "(move/remove/wrap/unwrap/duplicate/rename/set-property/reset-property)",
    },
    "cli.help.scaf.fe-nodes": {
        "ru": "узлы пачковой операции (move-nodes/remove-nodes): пути или имена компонентов "
              "через запятую или повтором флага; порядок не важен",
        "en": "nodes of a batch operation (move-nodes/remove-nodes): paths or component names, "
              "comma-separated or by repeating the flag; order does not matter",
    },
    "cli.help.scaf.fe-new-parent": {
        "ru": "новый контейнер: путь или Имя компонента (move/move-nodes)",
        "en": "new container: a path or a component Name (move/move-nodes)",
    },
    "cli.help.scaf.fe-container": {
        "ru": "Тип контейнера-обёртки (wrap)",
        "en": "Type of the wrapper container (wrap)",
    },
    "cli.help.scaf.fe-new-name": {
        "ru": "новое Имя узла (rename) или свойства (property-rename); "
              "для rename без флага Имя удаляется",
        "en": "the node's new Name (rename) or property's (property-rename); "
              "for rename without the flag, Name is removed",
    },
    "cli.help.scaf.fe-before": {
        "ru": "сосед (путь или Имя): вставить/переместить ПЕРЕД ним",
        "en": "sibling (a path or a Name): insert/move BEFORE it",
    },
    "cli.help.scaf.fe-after": {
        "ru": "сосед (путь или Имя): вставить/переместить ПОСЛЕ него",
        "en": "sibling (a path or a Name): insert/move AFTER it",
    },
    "cli.help.scaf.fe-key": {
        "ru": "имя свойства узла (set-property/reset-property)",
        "en": "node property name (set-property/reset-property)",
    },
    "cli.help.scaf.fe-value": {
        "ru": "скалярное значение или биндинг (set-property)",
        "en": "scalar value or binding (set-property)",
    },
    "cli.help.scaf.fe-value-yaml": {
        "ru": "составное значение готовым yaml-фрагментом (set-property)",
        "en": "a composite value as a ready yaml fragment (set-property)",
    },
    "cli.help.scaf.fe-fragment": {
        "ru": 'yaml-блок компонента или нескольких – список "-" или блоки подряд (insert-fragment)',
        "en": 'a yaml block of one component or several – a "-" list or blocks in a row (insert-fragment)',
    },
    "cli.help.scaf.fe-fragment-file": {
        "ru": "файл с yaml-блоком компонента (insert-fragment, вместо --fragment)",
        "en": "a file with a component's yaml block (insert-fragment, instead of --fragment)",
    },
    "cli.help.scaf.fe-new-type": {
        "ru": "новый Тип свойства (property-retype)",
        "en": "the property's new Type (property-retype)",
    },
    "cli.help.scaf.form-handlers": {
        "ru": "обработчики парного модуля компонента: список методов или заготовка обработчика; "
              "см. также form-tree – ид узлов, add-method – метод вне события",
        "en": "handlers of the component's paired module: a method list or a handler stub; see "
              "also form-tree for the node ids and add-method for a method outside any event",
    },
    "cli.help.scaf.fh-node": {
        "ru": "узел: путь или Имя компонента (создание обработчика; без --node/--key – "
              "список методов модуля)",
        "en": "node: a path or a component Name (handler creation; without --node/--key – "
              "the module's method list)",
    },
    "cli.help.scaf.fh-key": {
        "ru": "ключ события узла: ПриНажатии, ПослеСоздания, ...",
        "en": "node event key: OnClick, AfterCreate, ...",
    },
    "cli.help.scaf.fh-method": {
        "ru": "имя метода-обработчика (по умолчанию <Имя узла><Ключ>; "
              "существующий метод – только привязка в yaml)",
        "en": "handler method name (default <Name узла><Key>; "
              "an existing method – only the binding in yaml)",
    },
    "cli.help.scaf.fh-signature": {
        "ru": 'сигнатура события из ui-схемы, напр. '
              '"(Кнопка, СобытиеПриНажатии)->ничто" (без флага ищется в локальных данных)',
        "en": 'event signature from the ui schema, e.g. '
              '"(Button, OnClickEvent)->ничто" (without the flag it is looked up in the local data)',
    },
    "cli.help.scaf.dry-run": {
        "ru": "показать изменения (с текстами файлов), ничего не записывая",
        "en": "show the changes (with file texts) without writing anything",
    },
}


class MessageError(RuntimeError):
    pass


def _register_core() -> None:
    """Register the adapters' own messages. Called on import; safe to call again."""
    register(_CORE_MESSAGES)


def register(messages: dict[str, dict[str, str]]) -> None:
    """Add messages to the catalog. Every key must carry every language of LANGS."""
    for key, per_lang in messages.items():
        missing = [lang for lang in LANGS if lang not in per_lang]
        if missing:
            raise MessageError(f"Message '{key}' has no translation for: {', '.join(missing)}")
        known = _catalog.get(key)
        if known is not None and known != per_lang:
            raise MessageError(f"Message '{key}' is already registered with a different wording")
        _catalog[key] = dict(per_lang)


def registered_keys() -> list[str]:
    return sorted(_catalog)


def translations(key: str) -> dict[str, str] | None:
    entry = _catalog.get(key)
    return dict(entry) if entry else None


def set_lang(lang: str | None) -> None:
    """Pin the output language for the process (CLI --lang). None restores the lookup order."""
    global _selected
    if lang is not None and lang not in LANGS:
        raise MessageError(f"Unknown language '{lang}'. Available: {', '.join(LANGS)}")
    _selected = lang


def lang_from_argv(argv) -> str | None:
    """Read --lang out of raw argv, before the parser is built.

    The parser is built with translated help=, but argparse learns --lang only when it parses -
    too late to choose the help language. So the value is scanned out of argv beforehand.
    Accepts "--lang en" and "--lang=en". A value outside LANGS returns None: the language stays
    at its default and argparse rejects the bad value with its own message. env / locale need no
    prescan - t() already reads them through current_lang() when the parser is built.
    """
    for i, arg in enumerate(argv):
        value = None
        if arg == "--lang" and i + 1 < len(argv):
            value = argv[i + 1]
        elif arg.startswith("--lang="):
            value = arg[len("--lang="):]
        if value is not None:
            return value if value in LANGS else None
    return None


def _system_lang() -> str | None:
    code = ""
    try:
        code = _locale.getlocale()[0] or ""
    except (ValueError, TypeError):
        pass
    code = (code or os.environ.get("LC_ALL") or os.environ.get("LANG") or "").lower()
    # "ru_RU.UTF-8" and Windows' "Russian_Russia" both start with the language code.
    for lang in LANGS:
        if code.startswith(lang):
            return lang
    return None


def current_lang() -> str:
    if _selected is not None:
        return _selected
    env = os.environ.get(ENV_LANG, os.environ.get(_ENV_LANG_LEGACY, "")).strip().lower()
    if env in LANGS:
        return env
    return _system_lang() or DEFAULT_LANG


def name(value: str, section: str = "") -> str:
    """A metadata name spelled in the language of the CURRENT message.

    An English diagnostic that says "The element of kind 'Справочник' has no Представление" makes
    the reader look for words their own sources do not use. The pair always comes from the
    platform (the term dictionary and the metamodel), never from a translation, and a name the
    platform does not spell in English is returned as it is.
    """
    if current_lang() != "en" or not value:
        return value
    from xbsl import terms  # локальный импорт: i18n грузится раньше данных

    if section:
        english = terms.english(value, section)
        if english:
            return english
    if "." in value:
        return _dotted_name(value, section)
    # Without a section the dictionaries are tried in order: the compiler's own map first, then
    # the sections. A value of an enumeration (ВПроекте) lives only in `types`/`enums`, and
    # asking for it by hand at every call site is exactly what this fallback removes.
    from xbsl import metamodel, uischema

    for candidate in (
        terms.common_english(value),
        terms.english(value, "properties"),
        terms.english(value, "types"),
        terms.english(value, "enums"),
        # The metamodel and the ui schema name what the dictionaries do not: `Разрешения`,
        # `КонтрольДоступа`, `РежимУдаления` are properties of a configuration element, and
        # the pair there is the compiler's own `en=` argument.
        metamodel.english_name(value),
        uischema.english_property(value),
    ):
        if candidate:
            return candidate
    # A KEYWORD is bilingual too, only its pairs live in the grammar rather than in the term
    # dictionary: a message that says "Expected 'метод'" is useless to a project written
    # `method`. The lookup is last, so a name the dictionary knows never reaches it.
    return _keyword_english(value) or value


def _dotted_name(value: str, section: str = "") -> str:
    """A dotted name spelled segment by segment: `Параметры.ПолучитьПараметр` -> `Parameters.GetParameter`.

    The platform names the SEGMENTS, not the chain: neither the dictionary nor the metamodel
    knows `Источник.Поля` as one word. Translated only when every segment is a plain name and at
    least one of them has a pair - otherwise the chain comes back untouched, so a version number
    or a file name can never be mangled.
    """
    parts = value.split(".")
    if not all(part and (part.isidentifier() or part.replace("_", "").isalnum()) for part in parts):
        return value
    translated = [name(part, section) for part in parts]
    return ".".join(translated) if translated != parts else value


def _keyword_pairs() -> dict[str, str]:
    """{Russian keyword: its English form, case kept} out of the grammar tables."""
    global _keywords
    if _keywords is None:
        pairs: dict[str, str] = {}
        try:
            from xbsl import dataset

            table = (dataset.load_json("language.json") or {}).get("keywords") or {}
        except Exception:  # noqa: BLE001 - no data, no substitution
            table = {}
        for record in table.values():
            forms = record.get("forms") if isinstance(record, dict) else None
            if not forms:
                continue
            english = [f for f in forms if f.isascii()]
            russian = [f for f in forms if not f.isascii()]
            for word in russian:
                # `Выбор` -> `Case`, `выбор` -> `case`: the pair keeps the case of the first letter
                upper = word[:1].isupper()
                match = next((f for f in english if f[:1].isupper() == upper), None)
                if match:
                    pairs[word] = match
        _keywords = pairs
    return _keywords


def _keyword_english(value: str) -> str | None:
    return _keyword_pairs().get(value)


class _Names:
    """`{n[Ид]}` in a template - the metadata name spelled in the language of the message.

    A message that NAMES a property or a kind itself must follow the language of the reader:
    "The element has no Представление" sends an English-spelling project looking for a word its
    sources do not use. Writing the pair by hand at every call site would mean touching a
    hundred rules, so the substitution lives in the template: the map resolves the name through
    the platform dictionary (`name()`), never through a translation, and an unknown name comes
    back unchanged. A QUOTE from the sources - a keyword, the literal text of a compiler error -
    stays plain text in the template on purpose.
    """

    def __getitem__(self, key: str) -> str:
        return name(key)


_NAMES = _Names()


def t(key: str, /, **fields) -> str:
    """Translate a key and substitute the fields. An unknown key is returned unchanged.

    A template is always run through str.format, so a literal brace must be doubled: `{{}}`.
    Formatting conditionally - only when fields are passed - would turn a literal brace into a
    field the day someone adds one, and the failure would surface as a crash in a rule.
    """
    entry = _catalog.get(key)
    if entry is None:
        return key
    template = entry.get(current_lang()) or entry[DEFAULT_LANG]
    # A caller's own field wins: `n` is only the default metadata-name map, and one catalog
    # message (the data diff) has carried a field of that name since before the map existed.
    return template.format(**{"n": _NAMES, **fields})


class ArgumentParser(_argparse.ArgumentParser):
    """An ArgumentParser whose own `-h/--help` and group titles are translated.

    argparse takes those strings from its gettext catalog, i.e. always in English: in a
    Russian help screen the `-h, --help` line and the "options" / "positional arguments"
    headings stayed in the wrong language. Nested parsers inherit the parent's class
    (`add_subparsers` passes `parser_class=type(self)`), so building the root one with
    this class is enough.
    """

    def __init__(self, *, add_help: bool = True, **kwargs) -> None:
        # Keyword-only, and add_help is forced through kwargs: an explicit keyword next to
        # *args trips mypy's multiple-values check and fails the mypyc wheel build.
        kwargs["add_help"] = False
        super().__init__(**kwargs)
        self._positionals.title = t("cli.help.group.positional")
        self._optionals.title = t("cli.help.group.options")
        if add_help:
            self.add_argument("-h", "--help", action="help", help=t("cli.help.help"))


_register_core()
