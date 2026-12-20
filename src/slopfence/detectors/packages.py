"""SLOP001 and SLOP002: dependencies and imports that PyPI lacks, or has only just got.

SLOP001 reports a name that does not exist on PyPI. SLOP002 reports one that exists
but is too new to trust without a look (see ``squatting``). SLOP002 reads the
answers to SLOP001's lookups: it never causes a lookup of a name that SLOP001 would
not send.

Two checks:

* Declared dependencies are looked up by their distribution name. This is the
  most reliable signal. They are read from requirements files, pyproject.toml,
  setup.cfg, setup.py, Pipfile and ``pip install`` lines in Jupyter notebooks
  (see ``dependency.kind_of``).
* Imports in source code are opt-in (``check-imports``), because looking them
  up sends their names to PyPI and can reveal private package names. Even then
  they are only looked up when they are not stdlib, not part of the project,
  not installed, and not provided by a declared or locked distribution
  (``import yaml`` is provided by ``PyYAML``, see ``import_names``). Imports in
  the code cells of notebooks count too.

Nothing is looked up when the project or the environment may install packages
from a private index: a name missing from PyPI could then be a private package.
Nor is a name the project gives itself: a package that lives in the same
repository is not a hallucination.
"""

from __future__ import annotations

import codecs
import fnmatch
import importlib.metadata
import importlib.util
import json
import re
import sys
from bisect import bisect_left
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from slopfence.detectors.dependency import (
    INDEX_OPTION_STARTS,
    LINKS_OPTION_STARTS,
    MARKER_NAMES,
    REQ_COMMENT,
    Dependency,
    DependencyFile,
    Kind,
    egg_name,
    is_package_name,
    is_pip_option,
    kind_of,
    leading_name,
    lists_other_packages,
    parse_requirement,
    requirements_comment,
    text_lines,
)
from slopfence.detectors.import_names import IMPORT_NAMES, is_stdlib, provides
from slopfence.detectors.notebooks import MAX_BYTES, scan_notebook
from slopfence.detectors.setuptools_files import parse_setup_cfg, parse_setup_py
from slopfence.detectors.squatting import Risk, assess
from slopfence.indexes import is_public_index, pipfile_is_private, uses_private_index
from slopfence.models import NEW_PACKAGE_DAYS, Finding, plural
from slopfence.registry import (
    BatchRegistry,
    FactsRegistry,
    OfflineRegistry,
    Registry,
    is_pypi_name,
    normalize,
)
from slopfence.source import (
    ALL_RULES,
    IGNORE_FILE_RE,
    is_test_path,
    line_ignores,
    load,
    read_source,
)
from slopfence.source import relative_path as _rel

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib


# Per-requirement options that may follow a requirement on its line (--hash=...). A
# match starts where a run of white space starts, so a long run is only walked once.
_LINE_OPTIONS = re.compile(r"(?<!\s)\s+--[A-Za-z].*$")
# How a line starts that is an option, a URL or a path, and so names no package.
_NOT_A_NAME = ("-", "git+", "hg+", "svn+", "bzr+", "http:", "https:", "file:", ".", "/")
# How the markup of a document starts: an underline ("-----", "=====", "~~~~~"), a
# bullet ("- 4 GB RAM", "* 4 GB RAM", "+ 2 CPUs"), a directive (".. toctree::"), a
# quote ("> note"), the row of a table ("| a | b |"), literal text ("``pip``").
_MARKUP_STARTS = ("-", ".", "=", "~", "*", "+", ">", "|", "`")
# Of the lines that start like that, the ones that pip reads a requirement or an
# option from: an option ("-r", "--hash=..."), the folder itself (".", "..") with or
# without extras, a marker or an option of its own (".[dev]", ". ; python_version >=
# '3.9'", ". --config-settings x=y"), also when those follow on the next line (". \"),
# and a path, whose first word holds a separator ("./local", ".wheels/a.whl",
# ".\\local", "~/wheels/a.whl").
_OPTION_OR_PATH = re.compile(r"--?[A-Za-z]|\.{1,2}(?:$|\[|\s*;|\s+--?[A-Za-z]|\s+\\$)|[.~]\S*[/\\]")
# The name starts and ends with something that is not white space, so the white space
# around it belongs to one part of the pattern only (see ``dependency._REQUIREMENT``).
_TABLE_HEADER = re.compile(r"^\s*\[\[?\s*([^\]\s](?:[^\]]*[^\]\s])?)\s*\]\]?\s*(#.*)?$")
# What a table header may hold besides the names of its tables.
_HEADER_NOISE = re.compile(r"""[\s"']""")
# The name of no table: every name has its white space taken out. A search in the
# table of this name is a search in the whole file (see ``_LineFinder._search``).
_NO_TABLE = " "
# How a line goes on after its indentation when it sets the key that ``\1`` stands for
# (see ``_LineFinder._key_cells``). An entry of a table: ``name = ...`` or
# ``name.version = ...``. And what v0.2 took for one: ``name = ...`` only, in quotes
# that need not pair up. The line that opens an array is known in that way too.
_ENTRY = r"""(?:"\1"|'\1'|\1)\s*[=.]"""
_ENTRY_IN_V02 = r"""["']?\1["']?\s*="""
# What v0.3 took for the start and the end of a string, wherever it stands on a line.
_QUOTE = re.compile(r"""["']""")

# A Pipfile declares dependencies itself, so it is a dependency file, not a lock file.
LOCK_FILES = {"uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock"}
# Of the lock files, only this one records the indexes its packages come from.
INDEX_LOCK_FILES = {"Pipfile.lock"}
PIPFILE_TABLES = ("packages", "dev-packages")
# The keys of a Pipfile entry that comes from an index: Pipenv's own, and the PEP 508
# markers. An entry with any other key comes from somewhere else (git, path, file,
# url) or isn't understood (an unquoted dotted name makes a table inside a table).
_PIPFILE_INDEX_KEYS = MARKER_NAMES | {"version", "extras", "markers", "index", "editable"}
# The two files that setuptools reads as one distribution.
_SETUPTOOLS_KINDS = (Kind.SETUP_CFG, Kind.SETUP_PY)
# The kinds of file that define a package or an application of their own. Under a test
# folder such a file is a fixture (see ``DependencyFile.fixture``). A requirements file
# there is a real install list, and v0.2 already checked a ``pyproject.toml`` there.
_FIXTURE_KINDS = (Kind.SETUP_PY, Kind.SETUP_CFG, Kind.PIPFILE)
# The kinds of file that say where an install gets its packages. A private index in
# one of them also covers the files that can't say (see ``DependencyFile.inherits_index``).
_INSTALL_KINDS = (Kind.REQUIREMENTS, Kind.PYPROJECT, Kind.PIPFILE)
# The kinds of TOML file that can set a package index. One that can't be read may set
# a private index that nobody sees (see ``DependencyFile.unreadable``).
_INDEX_TOML_KINDS = (Kind.PYPROJECT, Kind.PIPFILE)
# The byte order marks pip knows a requirements file by. The marks of UTF-32 come
# first: the little-endian one starts with the mark of UTF-16.
_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
)
# The rules whose findings depend on answers from PyPI. A run that got no answer finds
# nothing for them, and that must never be read as "fixed".
PACKAGE_RULES = frozenset({"SLOP001", "SLOP002"})
# How many file names a note lists before it only counts the rest.
NOTE_FILE_LIMIT = 3


def asks_nobody(registry: Registry, private_index: str | None) -> bool:
    """Whether a run can't ask PyPI about anything: it is offline, or the environment
    configures a private index (``private_index`` says where)."""
    return bool(private_index) or isinstance(registry, OfflineRegistry)


def may_look_up(is_off: Callable[[str], bool], rules: Collection[str]) -> bool:
    """Whether names may be sent to PyPI from a place where some rules are switched off.

    ``is_off`` says whether a rule is switched off there: by an ignore comment for a
    line, or by ``per-file-ignores`` for a file. ``rules`` are the package rules that
    run.

    The lookups are SLOP001's. Where it is switched off nothing is sent, whatever
    else runs: that is what ignoring SLOP001 has meant since v0.2. Nor is anything
    sent where no rule that runs could report the answer.
    """
    return not is_off("SLOP001") and not all(is_off(rule) for rule in rules)


@dataclass
class ProjectIndex:
    """What the project declares: its own modules, its dependency files, its locked packages."""

    root: Path
    local_modules: set[str] = field(default_factory=set)
    # Every dependency file that was read, in the order of ``_by_project_path``.
    files: list[DependencyFile] = field(default_factory=list)
    # Distributions named in lock files (normalized), including indirect ones.
    locked: set[str] = field(default_factory=set)
    # Lock files that record a non-PyPI index.
    private_lock_files: list[str] = field(default_factory=list)
    # Lock files that record their indexes and could not be read.
    unreadable_lock_files: list[str] = field(default_factory=list)

    @property
    def declared(self) -> set[str]:
        """Every declared name, including suppressed and non-PyPI ones."""
        return {normalize(dep.name) for file in self.files for dep in file.dependencies}

    @property
    def own_names(self) -> set[str]:
        """The names the project's own packages go by (normalized).

        They come from every ``pyproject.toml``, ``setup.cfg`` and ``setup.py`` of the
        project. A dependency with such a name is a package of the same repository,
        so it is never looked up, wherever it is declared.
        """
        return {normalize(name) for file in self.files for name in file.project_names}

    @property
    def sourced_names(self) -> set[str]:
        """The packages (normalized) that some file takes from a place of their own.

        ``corp-auth @ git+https://...`` in one file says where ``corp-auth`` comes
        from. The same name without the URL in another file (a ``setup.py``, a
        constraints file, a notebook) is the same package. So it is never looked up,
        wherever it is declared.
        """
        return {
            normalize(dep.name)
            for file in self.files
            for dep in file.dependencies
            if dep.own_source
        }

    @property
    def private_index_files(self) -> list[str]:
        """Project files that let packages come from a non-PyPI index."""
        return [file.rel for file in self.files if file.private_index] + self.private_lock_files

    @property
    def unreadable_index_files(self) -> list[str]:
        """The files that may set a private index nobody can see: a ``pyproject.toml``,
        ``Pipfile`` or ``Pipfile.lock`` that could not be read."""
        return [file.rel for file in self.files if file.unreadable] + self.unreadable_lock_files

    @property
    def install_index_files(self) -> list[str]:
        """The files that say where an install gets its packages, and name a private
        index there or may name one.

        These are requirements files, ``pyproject.toml``, ``Pipfile`` and
        ``Pipfile.lock``. A ``setup.py`` with ``dependency_links`` is not one: it only
        speaks for itself. The files that could not be read come last (see
        ``unreadable_index_files``).
        """
        named = [f.rel for f in self.files if f.private_index and f.kind in _INSTALL_KINDS]
        return named + self.private_lock_files + self.unreadable_index_files


def build_index(
    root: Path,
    py_files: Iterable[Path],
    dep_files: Iterable[Path],
    lock_files: Iterable[Path] = (),
    imports: bool = True,
) -> ProjectIndex:
    """Collect the project's own modules, its dependencies and its locked packages.

    Every dependency file is read once, and everything SLOP001 knows about it comes
    from that one reading. The files may come in any order: they are put in one order
    here (see ``_by_project_path``). With ``imports`` False only the dependency check
    is prepared: the project's modules, the names in lock files and the imports in
    notebooks are left out, because only the import check asks for them.
    """
    index = ProjectIndex(root=root)
    for path in py_files if imports else ():
        index.local_modules.add(path.stem)
        for parent in path.parents:
            if parent == root or root not in parent.parents:
                break
            index.local_modules.add(parent.name)
    for path in _by_project_path(dep_files, root):
        file = parse_dependency_file(path, root, imports)
        file.fixture = file.kind in _FIXTURE_KINDS and _in_test_folder(path, root)
        index.files.append(file)
    _share_setuptools_sources(index.files)
    for path in _by_project_path(lock_files, root):
        if not imports and path.name not in INDEX_LOCK_FILES:
            continue  # a big lock file is only worth reading for its names
        names, private = parse_lock_file(path)
        index.locked |= {normalize(n) for n in names}
        if private:
            index.private_lock_files.append(_rel(path, root))
        elif private is None:
            index.unreadable_lock_files.append(_rel(path, root))
    return index


def _by_project_path(paths: Iterable[Path], root: Path) -> list[Path]:
    """``paths`` without doubles, ordered by their project-relative POSIX path.

    The one place that orders the dependency and lock files of a run. A note lists
    them in this order, and their names are looked up in it. It is the order of the
    findings, and the same on every operating system: ``Path`` objects themselves
    compare without case on Windows, and folder by folder everywhere.
    """
    return sorted(set(paths), key=lambda path: _rel(path, root))


def _in_test_folder(path: Path, root: Path) -> bool:
    """Whether a file lies under a test folder of the project (see ``source.is_test_path``).

    Only the folders inside the project count. A file outside ``root`` that is named
    on the command line is never in one, whatever the folders above it are called.
    """
    try:
        inside = path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return is_test_path(path.name, inside.as_posix())


def _share_setuptools_sources(files: list[DependencyFile]) -> None:
    """Let a ``setup.cfg`` and the ``setup.py`` next to it agree on where packages come from.

    setuptools reads the two as one distribution. Links or an index named in one of
    them (``dependency_links``, ``[easy_install] index_url``) hold for the
    requirements in the other.
    """
    setuptools_files = [file for file in files if file.kind in _SETUPTOOLS_KINDS]
    private = {PurePosixPath(file.rel).parent for file in setuptools_files if file.private_index}
    for file in setuptools_files:
        if PurePosixPath(file.rel).parent in private:
            file.make_private()


def parse_lock_file(path: Path) -> tuple[set[str], bool | None]:
    """Distribution names in a lock file, and whether it uses a private index.

    Lock files list every installed package, including indirect dependencies a
    project may import directly (``import idna`` with only ``requests`` declared).

    The second answer is None when nobody can say: the file records its indexes
    (``INDEX_LOCK_FILES``), and it could not be read. Its reader turned it down, or
    it is not UTF-8, or it can't be opened.
    """
    unknown = None if path.name in INDEX_LOCK_FILES else False
    text = read_source(path)
    if text is None:
        return set(), unknown
    try:
        if path.name == "Pipfile.lock":
            data = json.loads(text)
            meta = data.get("_meta", {}) if isinstance(data, dict) else {}
            names = {n for group in ("default", "develop") for n in data.get(group, {})}
            return names, pipfile_is_private({"source": meta.get("sources", [])})
        data = tomllib.loads(text)
    # RecursionError: arrays nested thousands deep, in a file nobody wrote by hand.
    except (ValueError, AttributeError, TypeError, RecursionError):
        return set(), unknown
    # uv.lock, poetry.lock and pdm.lock all have [[package]] tables with a name.
    packages = _array(data.get("package"))
    names = {p["name"] for p in packages if isinstance(p, dict) and isinstance(p.get("name"), str)}
    return names, False


@dataclass(frozen=True)
class _TomlLine:
    """One line of a TOML text, split up the way a TOML reader sees it."""

    code: str  # what is neither inside a string nor in the comment
    comment: str  # "#" included; "" if the line has none
    # (column, source) of each string that starts on the line, quotes and escapes
    # included. A multi-line string is kept whole, on the line it starts on.
    strings: tuple[tuple[int, str], ...]


def _multiline_end(line: str, i: int, delimiter: str) -> int:
    """Where a multi-line string that is open at ``line[i]`` ends: just after its
    closing delimiter, or -1 when it goes on to the next line.

    In a basic string (``\"\"\"``) a backslash escapes the next character. One or two
    quotes just before the delimiter belong to the string: ``'''a'''''`` is ``a''``.
    """
    quote = delimiter[0]
    while i < len(line):
        if quote == '"' and line[i] == "\\":
            i += 2
        elif line.startswith(delimiter, i):
            end = i + 3
            while end < min(len(line), i + 5) and line[end] == quote:
                end += 1
            return end
        else:
            i += 1
    return -1


def _toml_lines(text: str) -> list[_TomlLine]:
    """Each line of a TOML text, split into code, strings and comment.

    Tracks multi-line strings across lines, so a "#" inside a string never starts a
    comment and a bracket inside one is never code.
    """
    lines = text_lines(text)
    code: list[list[str]] = [[] for _ in lines]
    comments = [""] * len(lines)
    strings: list[list[tuple[int, str]]] = [[] for _ in lines]
    # (line, column, delimiter) of a multi-line string that is still open.
    opened: tuple[int, int, str] | None = None
    for n, line in enumerate(lines):
        i = 0
        while i < len(line):
            if opened:
                start, column, delimiter = opened
                end = _multiline_end(line, i, delimiter)
                if end == -1:
                    break
                i, opened = end, None
                block = "\n".join(lines[start : n + 1])
                strings[start].append((column, block[column : len(block) - len(line) + i]))
                continue
            if line.startswith(('"""', "'''"), i):
                opened, i = (n, i, line[i : i + 3]), i + 3
                continue
            ch = line[i]
            if ch in "\"'":
                j = i + 1
                while j < len(line) and line[j] != ch:
                    j += 2 if ch == '"' and line[j] == "\\" else 1
                strings[n].append((i, line[i : j + 1]))
                i = j + 1
                continue
            if ch == "#":
                comments[n] = line[i:]
                break
            code[n].append(ch)
            i += 1
    return [
        _TomlLine("".join(chars), comment, tuple(found))
        for chars, comment, found in zip(code, comments, strings, strict=True)
    ]


def _toml_string(source: str) -> str | None:
    """The value of a TOML string written as ``source``, or None if it is no string.

    TOML's own reader decodes it, so every way of writing a character (``\\"``,
    ``\\u0022``) gives the value that the reader of the whole file gave.
    """
    try:
        return tomllib.loads(f"v = {source}")["v"]
    except ValueError:  # the scanner split a string where TOML does not: no match
        return None


def _code_in_v03(line: str) -> str:
    """The code of a TOML line as v0.2 and v0.3 saw it when they counted brackets.

    They paired quotes up without escapes, and stopped at the first "#" outside them.
    Only ``_LineFinder.spec_in_v03`` reads this: it must find the line on which those
    versions reported an entry, their mistakes included.
    """
    code: list[str] = []
    quote: str | None = None
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        else:
            code.append(ch)
    return "".join(code)


def toml_comments(text: str) -> list[str]:
    """The comment part of each line ("" if none), ignoring "#" inside TOML strings.

    Tracks multi-line strings across lines so quoted values can never carry
    a slopfence directive.
    """
    return [line.comment for line in _toml_lines(text)]


def _is_too_large(path: Path) -> bool:
    """Whether a notebook is larger than ``notebooks.MAX_BYTES``, so it is not read."""
    try:
        return path.stat().st_size > MAX_BYTES
    except OSError:
        return False  # it can't be read at all, which the caller finds out next


def _unread_requirements(path: Path, rel: str) -> DependencyFile:
    """What a requirements file that can't be read as UTF-8 says about package sources.

    pip reads more than UTF-8: UTF-16 with a byte order mark (what ``>`` writes in
    Windows PowerShell), and the encoding of the user's locale. The packages of such
    a file are not looked up, as in v0.2. What the file says about where packages
    come from is plain ASCII in each of these encodings, so it is read all the same:
    its index options, and its entries with a source of their own
    (``name @ git+...``, ``-e ...#egg=name``). The files that inherit from this one,
    and the files that name such a package again, keep their names on the machine.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return DependencyFile(rel, Kind.REQUIREMENTS)
    mark, encoding = next(
        (found for found in _BYTE_ORDER_MARKS if data.startswith(found[0])), (b"", "latin-1")
    )
    found = _parse_requirements(data[len(mark) :].decode(encoding, "replace"), rel)
    found.dependencies = [dep for dep in found.dependencies if dep.own_source]
    return found


def parse_dependency_file(path: Path, root: Path, imports: bool = False) -> DependencyFile:
    """What one dependency file of any kind declares. Empty when it can't be read.

    ``path`` is a file that ``kind_of`` calls a dependency file. Any other file is
    read as a requirements file, the one format that has no fixed name. With
    ``imports`` the imports in a notebook's code cells are collected too.
    """
    kind = kind_of(path, root) or Kind.REQUIREMENTS
    rel = _rel(path, root)
    if kind is Kind.SETUP_PY:
        # A Python file: parsed like any other, never executed. One that the parser
        # gives up on declares nothing that can be read.
        src = load(path, root)
        return parse_setup_py(src) if src is not None else DependencyFile(rel, kind)
    if kind is Kind.NOTEBOOK and _is_too_large(path):
        return DependencyFile(rel, kind, too_large=True)
    text = read_source(path)
    if text is None:
        if kind is Kind.REQUIREMENTS:
            return _unread_requirements(path, rel)
        # Not UTF-8, or it can't be opened: the TOML reader takes no such file either.
        return DependencyFile(rel, kind, unreadable=kind in _INDEX_TOML_KINDS)
    if kind is Kind.NOTEBOOK:
        return scan_notebook(text, rel, imports)
    if kind is Kind.SETUP_CFG:
        return parse_setup_cfg(text, rel)
    # Directives only count inside real comments, never inside values or URLs.
    if kind is Kind.REQUIREMENTS:
        found = _parse_requirements(text, rel)
        comments = [requirements_comment(line) for line in text_lines(text)]
    else:
        found = (
            _parse_pyproject(text, rel, _in_test_folder(path, root))
            if kind is Kind.PYPROJECT
            else _parse_pipfile(text, rel)
        )
        comments = toml_comments(text)
    if any(IGNORE_FILE_RE.search(c) for c in comments):
        for dep in found.dependencies:
            dep.ignored = ALL_RULES
    return found


def _pip_lines(lines: list[str]) -> list[tuple[int, str]]:
    """The lines of a requirements file as pip reads them, each with the number
    (1-based) of the line of the file that it is on.

    pip ends a line wherever ``str.splitlines`` ends one: also at a form feed, at
    U+0085 and at U+2028. git and an editor do not (see ``text_lines``, which gives
    ``lines``). So one line of the file can hold several lines for pip, and an index
    option or a git entry after such a character is one of them.
    """
    return [(number, piece) for number, line in enumerate(lines, 1) for piece in line.splitlines()]


def _requirements_sources(lines: Iterable[str]) -> tuple[bool, bool]:
    """Which package sources other than PyPI a requirements file names itself.

    ``lines`` are the lines as pip reads them (see ``_pip_lines``).

    The first answer is a non-PyPI ``--index-url`` or ``--extra-index-url``. The
    second is ``--find-links`` or ``--no-index``: no index, but a name that PyPI
    doesn't have may come from there. pip reads options from a line that starts
    with one, and such a line may hold several. A requirement that goes on with one
    (``corp-auth==1.0 --extra-index-url ...``) counts too: pip takes no index from
    there, but whoever wrote the line meant one.
    """
    index = links = False
    for raw in lines:
        words = REQ_COMMENT.sub("", raw).split()
        first = next((n for n, word in enumerate(words) if word.startswith("-")), None)
        if first is None or (first and parse_requirement(" ".join(words[:first])) is None):
            continue
        options = words[first:]
        for word, following in zip(options, [*options[1:], ""], strict=True):
            if is_pip_option(word, "-f", LINKS_OPTION_STARTS):
                links = True
            elif is_pip_option(word, "-i", INDEX_OPTION_STARTS):
                # The URL is attached ("--index-url=URL", "-iURL") or it is the next word.
                attached = word.partition("=")[2] if word.startswith("--") else word[2:]
                index = index or not is_public_index(attached or following)
    return index, links


def _last_lines(lines: list[str]) -> list[int]:
    """For each line of a requirements file, the number (0-based) of the last line of
    the requirement it is part of.

    A line that ends with a backslash goes on in the next one: a pin with its
    ``--hash`` options is written that way. A comment line never goes on. pip only
    takes a comment at the end of the last line: anywhere before it, the comment
    would swallow the rest of the requirement.
    """
    last = list(range(len(lines)))
    # From the end, so that a file of nothing but lines that go on is walked once.
    for at in range(len(lines) - 2, -1, -1):
        if lines[at].endswith("\\") and not lines[at].lstrip().startswith("#"):
            last[at] = last[at + 1]
    return last


def _requirements_ignores(lines: list[str]) -> list[frozenset[str]]:
    """The rules that ignore comments switch off for each line of a requirements file.

    An ignore comment covers the line of the file that it is on, all of it: also what
    stands before it on a line that pip reads as several (see ``_pip_lines``). One at
    the end of a requirement that goes on covers the lines before it too.
    """
    own = [line_ignores(requirements_comment(line)) for line in lines]
    return [found | own[last] for found, last in zip(own, _last_lines(lines), strict=True)]


def _parse_requirements(text: str, rel: str) -> DependencyFile:
    """Dependencies in a requirements file, with the line each one is on.

    A line must be a valid requirement. A file with more prose lines than
    requirements is a document that is only named like a requirements file, and
    none of its names is looked up. So is a file with a line that only a document
    has: an underline, a bullet, a directive (see ``_MARKUP_STARTS``). pip reads no
    package from such a line: it turns the file down, or takes the line for an
    option that says nothing. A line that goes on from the one before (it ended
    with a backslash) is part of that line, whatever it starts with.

    What a document says still counts. Its names are declared, and an entry with a
    source of its own (``name @ git+...``) keeps that package from being looked up
    in every other file. So a wrong guess about a file can only keep names on the
    machine. A list for another package manager yields nothing. The index options
    of the file count in every case.
    """
    lines = text_lines(text)
    pip_lines = _pip_lines(lines)
    # With another source than PyPI, a name missing from PyPI may be a private package.
    private_index, links = _requirements_sources(line for _, line in pip_lines)
    if lists_other_packages(PurePosixPath(rel)):
        return DependencyFile(rel, Kind.REQUIREMENTS, private_index=private_index)
    deps = []
    valid = prose = 0
    # Whether any line uses pip's own syntax: an option, a URL, a version, an extra.
    # Whether any line is the markup of a document. And whether the line before
    # ended with a backslash: pip then reads the two as one.
    pip_syntax = markup = continued = False
    ignores = _requirements_ignores(lines)
    for lineno, raw in pip_lines:
        ignored = ignores[lineno - 1]
        if len(raw) != len(lines[lineno - 1]):
            # One of several lines that pip reads from this line of the file. Each can
            # have a comment of its own, and only the first is the comment of the line.
            ignored |= line_ignores(requirements_comment(raw))
        line = REQ_COMMENT.sub("", raw).strip()
        goes_on, continued = continued, line.endswith("\\")
        if not line:
            continue
        if not goes_on and line.startswith(_MARKUP_STARTS) and not _OPTION_OR_PATH.match(line):
            markup = True
            continue
        if line.startswith(_NOT_A_NAME):
            pip_syntax = True
            # Options and bare URLs/paths: the name is only known from #egg=.
            if name := egg_name(line):
                deps.append(
                    Dependency(name, rel, lineno, validate=False, ignored=ignored, own_source=True)
                )
            continue
        spec = _LINE_OPTIONS.sub("", line.rstrip("\\").rstrip())
        parsed = parse_requirement(spec)
        if parsed is None:
            # "This file lists..." is prose; "{% if x %}" is templating and neither.
            # The name a line starts with is declared, though never looked up: v0.2
            # took "corp-auth=1.0" for a requirement, and an ignore comment on it
            # kept the import of that package on the machine too.
            if name := leading_name(line):
                prose += 1
                deps.append(Dependency(name, rel, lineno, validate=False, ignored=ignored))
            continue
        valid += 1
        pip_syntax = pip_syntax or not parsed.bare or spec != line
        # A URL in an option after the requirement counts like one in the requirement
        # (see ``parse_requirement``): v0.2 kept the name of such a line on the machine.
        sourced = parsed.direct or "://" in line
        deps.append(
            Dependency(
                parsed.name,
                rel,
                lineno,
                validate=not (sourced or private_index or links),
                ignored=ignored,
                own_source=sourced,
            )
        )
    found = DependencyFile(rel, Kind.REQUIREMENTS, deps, private_index=private_index)
    if prose > valid or markup:
        for dep in deps:
            dep.validate = False
    else:
        found.plain_list = valid > 0 and not pip_syntax
    return found


def _table_ranges(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Map each TOML table header to its (first, last) 0-based line range.

    A header is known by its name without spaces and quotes:
    ``[packages."ghost-lib"]`` is ``packages.ghost-lib``.
    """
    headers = [(i, m.group(1)) for i, line in enumerate(lines) if (m := _TABLE_HEADER.match(line))]
    ranges = {}
    for n, (start, name) in enumerate(headers):
        end = headers[n + 1][0] - 1 if n + 1 < len(headers) else len(lines) - 1
        ranges.setdefault(_HEADER_NOISE.sub("", name), (start, end))
    return ranges


def _header_in_v02(line: str) -> str:
    """The name v0.2 knew the table header on ``line`` by: its text without spaces.

    Quotes and tabs stayed in the name, so v0.2 found no table whose header is
    written with one: ``[tool.poetry."dependencies"]``.
    """
    # The line is one that ``_table_ranges`` took for a header, so there is a match.
    return _TABLE_HEADER.match(line).group(1).replace(" ", "")


class _LineFinder:
    """Find the physical line of each dependency entry within its own TOML table."""

    def __init__(self, text: str) -> None:
        """``text`` is the whole pyproject.toml."""
        self.lines = text_lines(text)
        self.toml_lines = _toml_lines(text)
        self.ranges = _table_ranges(self.lines)
        # (line, column) of entries already matched, so repeated specs map to
        # successive occurrences and several entries can share one line.
        self.used: set[tuple[int, int]] = set()
        # The same for the searches that ``key_in_v02`` and ``spec_in_v03`` make.
        self._used_by_v02: set[tuple[int, int]] = set()
        self._used_by_v03: set[tuple[int, int]] = set()
        self._used_by_v02_file: set[tuple[int, int]] = set()
        # The code of each line (0-based), in which the brackets of an array are
        # counted. And the same as v0.3 saw it, for ``spec_in_v03``.
        self._code = [line.code for line in self.toml_lines]
        self._code_in_v03 = [_code_in_v03(line) for line in self.lines]
        # What a search found out that a later one asks for again, so that a file of
        # thousands of entries is gone through once and not once for each entry: the
        # lines of an array, the lines that set a key, the places where v0.3 saw a
        # string, and how far the search for one thing in one span of lines has got.
        self._arrays: dict[tuple[int, int, str, bool], tuple[int, int] | None] = {}
        self._keys: dict[tuple[str, str, bool], list[tuple[int, int]]] = {}
        self._seen_by_v03: dict[str, list[tuple[int, int]]] = {}
        self._resume: dict[tuple[tuple[str, str], int, int], int] = {}

    def _array_range(
        self, start: int, end: int, key: str, code: Sequence[str]
    ) -> tuple[int, int] | None:
        """Lines spanned by `key = [ ... ]` inside a table.

        The brackets are counted in ``code``, the code of each line of the file.
        """
        asked = (start, end, key, code is self._code)
        if asked in self._arrays:
            return self._arrays[asked]
        opened = self._key_cells(_ENTRY_IN_V02, key, commented=True)
        at = bisect_left(opened, (start,))
        span = None
        if at < len(opened) and opened[at][0] <= end:
            i = opened[at][0]
            span = i, end
            depth, seen_open = 0, False
            for j in range(i, end + 1):
                depth += code[j].count("[") - code[j].count("]")
                seen_open = seen_open or "[" in code[j]
                if seen_open and depth <= 0:
                    span = i, j
                    break
        self._arrays[asked] = span
        return span

    def _search(
        self,
        table: str,
        cells: Sequence[tuple[int, int]],
        mark: tuple[str, str],
        array: str | None = None,
        used: set[tuple[int, int]] | None = None,
        code: Sequence[str] | None = None,
    ) -> int:
        """The line (1-based) of the first match in a table that no earlier search
        took, or the first line of the table when there is none.

        ``cells`` holds the (line, column) of every match in the file (0-based), in
        the order of the file. A table without a header of its own is searched for
        in the whole file. ``array`` narrows the search to that array of the table,
        which ends where the brackets in ``code`` say (by default, the code outside
        strings and comments). ``used`` holds the matches that are taken: the
        finder's own, unless another set is given. ``mark`` says what kind of thing
        is searched for, and which one: the next search for it in the same lines
        goes on where this one stops, as every match before that is taken for good.
        """
        used = self.used if used is None else used
        code = self._code if code is None else code
        start, end = self.ranges.get(table, (0, len(self.lines) - 1))
        if array is not None and (span := self._array_range(start, end, array, code)):
            start, end = span
        asked = (mark, start, end)
        at = self._resume.get(asked)
        if at is None:
            at = bisect_left(cells, (start,))
        line = start + 1
        while at < len(cells) and cells[at][0] <= end:
            cell = cells[at]
            at += 1
            if cell not in used:
                used.add(cell)
                line = cell[0] + 1
                break
        self._resume[asked] = at
        return line

    def _is_commented_out(self, i: int) -> bool:
        """Whether line ``i`` (0-based) holds a comment and nothing else."""
        return self.lines[i].lstrip().startswith("#")

    @cached_property
    def _starts(self) -> list[tuple[str, int]]:
        """(text, line) of what each line (0-based) starts with, sorted: the lines
        that start with a given text stand together.

        A line starts with what follows its indentation, and a line with a quote
        there also with what follows that quote: a key can be written in quotes.
        """
        starts = []
        for i, line in enumerate(self.lines):
            text = line.lstrip()
            starts.append((text, i))
            if text.startswith(('"', "'")):
                starts.append((text[1:], i))
        return sorted(starts)

    def _key_cells(self, rest: str, name: str, commented: bool = False) -> list[tuple[int, int]]:
        """(line, 0) of each line (0-based) that sets the key ``name``, in order.

        ``rest`` is the pattern for such a line after its indentation, with ``\\1``
        for the name: ``_ENTRY`` or ``_ENTRY_IN_V02``. A line that is commented out
        only counts with ``commented``.

        The name is read from the front of the text, as a group of its own length,
        and the line follows it. So one compiled pattern serves every name of that
        length: compiling one for each name took longer than the search itself.
        Only the lines that can match are tried. They start with the name, or with
        the name without the white space in front of it, which the indentation of
        the line can stand for.
        """
        asked = (rest, name, commented)
        if asked not in self._keys:
            pattern = re.compile(rf"(?s)(.{{{len(name)}}})\s*{rest}")
            lines: set[int] = set()
            for start in {name, name.lstrip()}:
                at = bisect_left(self._starts, (start,))
                while at < len(self._starts) and self._starts[at][0].startswith(start):
                    lines.add(self._starts[at][1])
                    at += 1
            self._keys[asked] = [
                (i, 0)
                for i in sorted(lines)
                if (commented or not self._is_commented_out(i))
                and pattern.match(name + self.lines[i])
            ]
        return self._keys[asked]

    @cached_property
    def _strings(self) -> dict[str, list[tuple[int, int]]]:
        """(line, column) of each string of the file (0-based), in order, by the
        value that the string reads as.

        A string is known by what it says, not how it is written. Text in a comment
        is no string, so a commented-out entry is not among them.
        """
        found: dict[str, list[tuple[int, int]]] = {}
        for i, line in enumerate(self.toml_lines):
            for column, source in line.strings:
                value = _toml_string(source)
                if value is not None:
                    found.setdefault(value, []).append((i, column))
        return found

    @cached_property
    def _quotes(self) -> dict[str, list[tuple[int, int]]]:
        """(line, column) of each quote character of the file (0-based), in order, by
        the text between it and the next quote character or the end of its line.

        A line that is commented out has none: v0.3 did not look at it.
        """
        found: dict[str, list[tuple[int, int]]] = {}
        for i, line in enumerate(self.lines):
            if self._is_commented_out(i):
                continue
            before, *parts = _QUOTE.split(line)
            column = len(before)
            for part in parts:
                found.setdefault(part, []).append((i, column))
                column += len(part) + 1
        return found

    def _cells_in_v03(self, spec: str) -> list[tuple[int, int]]:
        """(line, column) of each place (0-based) where v0.3 saw the string ``spec``,
        in order: a quote character, the text of ``spec``, the same quote character.

        Looked up once for each string, among the quote characters that the first
        part of ``spec`` follows, up to its own first quote character.
        """
        if spec not in self._seen_by_v03:
            size = len(spec) + 2
            cells: list[tuple[int, int]] = []
            free = (0, 0)
            for cell in self._quotes.get(_QUOTE.split(spec, maxsplit=1)[0], ()):
                i, column = cell
                line = self.lines[i]
                # v0.3 went on behind a match, so it never saw one that starts inside
                # another: of '"a"a"a"' it took the first "a" and the last.
                if (
                    cell >= free
                    and line.startswith(spec, column + 1)
                    and line[column + size - 1 : column + size] == line[column]
                ):
                    cells.append(cell)
                    free = (i, column + size)
            self._seen_by_v03[spec] = cells
        return self._seen_by_v03[spec]

    def spec(self, table: str, array: str, spec: str) -> int:
        """The line (1-based) of the requirement string ``spec`` in ``table.array``.

        An entry written with escapes (``"pkg; python_version<\\"3.12\\""``) is found
        on its own line too, so the ignore comment there applies to it.
        """
        return self._search(table, self._strings.get(spec, ()), ("spec", spec), array)

    def spec_in_v03(self, table: str, array: str, spec: str) -> int:
        """The line (1-based) on which v0.3 reported the requirement string ``spec``.

        v0.3, like v0.2, looked for the string as TOML reads it in the text as it is
        written, and paired quotes up without escapes to find the end of the array.
        An entry written with escapes it reported on the line that opens its array.
        That is where a user of v0.3 put the ignore comment for it.
        """
        return self._search(
            table,
            self._cells_in_v03(spec),
            ("v03", spec),
            array,
            used=self._used_by_v03,
            code=self._code_in_v03,
        )

    def key(self, table: str, name: str) -> int:
        """The line (1-based) of the entry ``name`` of a table.

        That is the line that starts with the key (``name = ...``, or
        ``name.version = ...``). An entry that is a table of its own is on the line
        of its header: ``[packages.name]``.
        """
        if own := self.ranges.get(f"{table}.{name}"):
            return own[0] + 1
        return self._search(table, self._key_cells(_ENTRY, name), ("key", name))

    def key_in_v02(self, table: str, name: str) -> int:
        """The line (1-based) on which v0.2 reported the entry ``name`` of a table.

        v0.2 only knew the form ``name = ...``. An entry in another form (a table of
        its own, a dotted key) it reported on the header of ``table``, and without
        such a header on the first ``name = ...`` line of the file, or on line 1.
        That is where a user of v0.2 put the ignore comment for it.
        """
        cells = self._key_cells(_ENTRY_IN_V02, name)
        return self._search(table, cells, ("v02", name), used=self._used_by_v02)

    def key_in_v02_file(self, table: str, name: str) -> int | None:
        """The line (1-based) on which v0.2 reported the entry ``name`` of a table
        whose header it did not know. None for a table whose header it knew, and for
        one without a header.

        v0.2 knew a header by its text without spaces (see ``_header_in_v02``). A table
        under any other header it looked for in the whole file: it reported the entry
        on the first ``name = ...`` line there, or on line 1. ``key_in_v02`` looks in
        the table itself, as v0.3 did, so a comment in either place still counts.
        """
        own = self.ranges.get(table)
        if own is None or _header_in_v02(self.lines[own[0]]) == table:
            return None
        # The same lines as ``key_in_v02`` takes, looked for in the whole file. A mark
        # of its own: this search has its own set of taken matches.
        cells = self._key_cells(_ENTRY_IN_V02, name)
        return self._search(
            _NO_TABLE, cells, ("v02 in the file", name), used=self._used_by_v02_file
        )

    def ignored(self, line: int) -> frozenset[str]:
        """The rules that an ignore comment on a line (1-based) switches off."""
        lines = self.toml_lines
        return line_ignores(lines[line - 1].comment if 0 < line <= len(lines) else "")


def _load_toml(text: str) -> dict | None:
    """The tables of a TOML file, or None when it can't be read.

    Not only a file that is not TOML: one with a number too long to convert, or with
    arrays nested thousands deep, can't be read either. Every ``pyproject.toml`` and
    ``Pipfile`` of the project is read, so no such file may end the run.
    """
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError):
        return None


def _table(value: object) -> dict:
    """``value`` if it is a TOML table, else an empty one.

    A file can be valid TOML and still have another shape than its format asks for
    (``project = "demo"``). Such a part is read as if it were not there.
    """
    return value if isinstance(value, dict) else {}


def _array(value: object) -> list:
    """``value`` if it is a TOML array, else an empty one (see ``_table``)."""
    return value if isinstance(value, list) else []


def _parse_pyproject(text: str, rel: str, in_test_folder: bool = False) -> DependencyFile:
    """Dependencies in pyproject.toml: PEP 621, dependency groups, Poetry tables and,
    outside a test folder, ``[build-system] requires`` (see ``_in_test_folder``)."""
    found = DependencyFile(rel, Kind.PYPROJECT)
    data = _load_toml(text)
    if data is None:
        found.unreadable = True
        return found
    finder = _LineFinder(text)
    deps = found.dependencies
    project = _table(data.get("project"))
    project_name = normalize(project["name"]) if isinstance(project.get("name"), str) else None
    tool = _table(data.get("tool"))
    uv_sources = {normalize(n) for n in _table(_table(tool.get("uv")).get("sources"))}
    private_index = found.private_index = uses_private_index(tool)

    def add_spec(table: str, array: str, spec: object, inherits_index: bool = False) -> None:
        """Record one PEP 508 requirement string from ``table.array``.

        A string that is no requirement is never looked up. The name it starts with
        is declared all the same (see ``dependency.leading_name``), and a
        ``[tool.uv.sources]`` entry for it still counts. ``inherits_index`` marks the
        lists that a private index in another project file covers as well (see
        ``Dependency.inherits_index``): ``[build-system] requires`` is one of them.
        """
        if not isinstance(spec, str):
            return
        parsed = parse_requirement(spec)
        name = parsed.name if parsed else leading_name(spec)
        # Not a self-reference like "pkg[extra]" either.
        if name is None or normalize(name) == project_name:
            return
        line = finder.spec(table, array, spec)
        direct = parsed.direct if parsed else "://" in spec
        sourced = direct or normalize(name) in uv_sources
        validate = parsed is not None and not (private_index or sourced)
        # A comment on the line where v0.3 reported the entry kept its name on the
        # machine. It still does, also where the entry is reported on another line.
        ignored = finder.ignored(line) | finder.ignored(finder.spec_in_v03(table, array, spec))
        deps.append(
            Dependency(
                name,
                rel,
                line,
                validate,
                ignored,
                own_source=sourced,
                inherits_index=inherits_index,
            )
        )

    for spec in _array(project.get("dependencies")):
        add_spec("project", "dependencies", spec)
    # [build-system] requires (PEP 518): pip installs and runs them when it builds
    # the project from source (`pip install .` or an sdist); installing a wheel runs
    # no build backend (#73). They are marked ``inherits_index``: the project's own
    # index serves them like the rest of the build, so a private index in any other
    # project file keeps them on the machine. Under a test folder they are not read
    # at all: a fixture names its build backend on purpose.
    if not in_test_folder:
        for spec in _array(_table(data.get("build-system")).get("requires")):
            add_spec("build-system", "requires", spec, inherits_index=True)
    optional_table = (
        "project.optional-dependencies"
        if "project.optional-dependencies" in finder.ranges
        else "project"
    )
    for group, specs in _table(project.get("optional-dependencies")).items():
        array = group if optional_table != "project" else "optional-dependencies"
        for spec in _array(specs):
            add_spec(optional_table, array, spec)
    for group, specs in _table(data.get("dependency-groups")).items():
        for spec in _array(specs):
            add_spec("dependency-groups", group, spec)

    poetry = _table(tool.get("poetry"))
    # The project's own name: PEP 621, or Poetry's table in files written before it.
    found.project_names = {
        name for name in (project.get("name"), poetry.get("name")) if isinstance(name, str)
    }
    tables = {
        "tool.poetry.dependencies": _table(poetry.get("dependencies")),
        "tool.poetry.dev-dependencies": _table(poetry.get("dev-dependencies")),
    }
    for group, body in _table(poetry.get("group")).items():
        tables[f"tool.poetry.group.{group}.dependencies"] = _table(_table(body).get("dependencies"))
    for table, entries in tables.items():
        for name, spec in entries.items():
            if name.lower() == "python":
                continue
            specs = spec if isinstance(spec, list) else [spec]
            external = any(
                isinstance(s, dict) and {"path", "git", "url", "source"} & set(s) for s in specs
            )
            line = finder.key(table, name)
            validate = not (external or private_index) and is_package_name(name)
            # A comment on the line where v0.2 reported the entry kept its name on the
            # machine. It still does, also where the entry is reported on another line.
            ignored = finder.ignored(line)
            if "SLOP001" not in ignored:
                ignored |= finder.ignored(finder.key_in_v02(table, name))
                if (line_in_v02 := finder.key_in_v02_file(table, name)) is not None:
                    ignored |= finder.ignored(line_in_v02)
            deps.append(Dependency(name, rel, line, validate, ignored, own_source=external))
    return found


def _pipfile_entry_is_public(spec: object, public: set[str]) -> bool:
    """Whether a Pipfile entry comes from PyPI, as far as the file says.

    ``public`` holds the names of the file's sources that are PyPI.
    """
    if isinstance(spec, str):
        return "://" not in spec
    if not isinstance(spec, dict) or not set(spec) <= _PIPFILE_INDEX_KEYS:
        return False
    index = spec.get("index")
    return index is None or (isinstance(index, str) and index in public)


def _parse_pipfile(text: str, rel: str) -> DependencyFile:
    """Dependencies in a Pipfile's ``[packages]`` and ``[dev-packages]`` tables.

    An entry that comes from git, a path, a URL or an index that is not one of the
    file's PyPI sources is declared but not looked up. So is one that isn't
    understood, and one whose key is not a package name.
    """
    found = DependencyFile(rel, Kind.PIPFILE)
    data = _load_toml(text)
    if data is None:
        found.unreadable = True
        return found
    finder = _LineFinder(text)
    private = found.private_index = pipfile_is_private(data)
    sources = data.get("source")
    # Pipenv's default source is PyPI, named "pypi".
    public = {"pypi"} if not sources else set()
    for source in sources if isinstance(sources, list) else []:
        if isinstance(source, dict) and is_public_index(source.get("url")):
            public.update(name for name in [source.get("name")] if isinstance(name, str))
    for table in PIPFILE_TABLES:
        entries = data.get(table)
        for name, spec in entries.items() if isinstance(entries, dict) else ():
            line = finder.key(table, name)
            from_index = _pipfile_entry_is_public(spec, public)
            found.dependencies.append(
                Dependency(
                    name,
                    rel,
                    line,
                    validate=from_index and not private and is_package_name(name),
                    ignored=finder.ignored(line),
                    own_source=not from_index,
                )
            )
    return found


def _installed_modules() -> set[str]:
    try:
        return set(importlib.metadata.packages_distributions())
    except Exception:  # pragma: no cover - broken environments
        return set()


def _is_installed(name: str, installed: set[str]) -> bool:
    if name in installed:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# A dependency file with some of its dependencies.
_FileDependencies = tuple[DependencyFile, list[Dependency]]


def _listed(files: Sequence[str]) -> str:
    """File names for a note: the first few, then how many more there are."""
    shown = ", ".join(files[:NOTE_FILE_LIMIT])
    more = len(files) - NOTE_FILE_LIMIT
    return f"{shown} and {plural(more, 'more file')}" if more > 0 else shown


def _package_names(module: str) -> list[str]:
    """The names a PyPI package that provides ``import module`` may have.

    Sorted, so that requests go out in the same order on every run. Empty for a
    module whose name PyPI can't hold as a package name (``_speedups``, ``café``):
    no registry is asked about it, so none can call it missing.
    """
    return sorted(name for name in {module, module.replace("_", "-")} if is_pypi_name(name))


class PackageChecker:
    """Looks up dependencies and imports on PyPI, for both package rules.

    SLOP001 reports the ones that don't exist, and SLOP002 the ones that are new.
    """

    def __init__(
        self,
        index: ProjectIndex,
        registry: Registry,
        known_packages: Iterable[str] = (),
        private_index: str | None = None,
        inherited_from: Iterable[str] = (),
        private_from: Iterable[str] = (),
        *,
        now: float,
        rules: Iterable[str] = PACKAGE_RULES,
        min_package_age: int = NEW_PACKAGE_DAYS,
    ) -> None:
        """``private_index`` says where the environment configures a non-PyPI index, if anywhere.

        ``inherited_from`` are the project files whose private index also covers the
        dependency files that name no index themselves (see
        ``DependencyFile.inherits_index``). A file that could not be read is among
        them: it may set one. Empty when that is switched off.

        ``private_from`` are the project files that name a private index, or may name
        one (see ``ProjectIndex.private_index_files`` and
        ``unreadable_index_files``), filtered the way ``inherited_from`` is. A name in
        ``[build-system] requires`` is held back when any of them does (see
        ``Dependency.inherits_index``), whatever kind of file it is.

        ``rules`` are the package rules that report. ``now`` (Unix seconds) is the
        time SLOP002 counts a package's age from, and ``min_package_age`` the days a
        package must have been on PyPI.
        """
        self.index = index
        self.registry = registry
        self._rules = PACKAGE_RULES & frozenset(rules)
        self._now = now
        self._min_age = min_package_age
        # Private/internal packages the user vouches for; globs allowed ("corp-*").
        self._known = [normalize(p) for p in known_packages]
        # Where the environment configures a non-PyPI index (pip.conf, PIP_INDEX_URL...).
        self.private_index = private_index
        self.inherited_from = list(inherited_from)
        self.private_from = list(private_from)
        # Names that are never looked up, in whichever file they are declared.
        self._not_from_pypi = index.own_names | index.sourced_names
        self._installed = _installed_modules()
        # The distributions an import can come from. One of the project's own counts
        # too: a compiled package (Rust, C) has no Python source in the tree.
        self._provided_by = index.declared | index.locked | index.own_names
        # Import name -> whether PyPI has a package for it (None: no answer, or not asked).
        self._on_pypi: dict[str, bool | None] = {}
        # Import name -> the names to ask PyPI about ([] when it needs no lookup).
        self._candidates: dict[str, list[str]] = {}
        # Whether the registry had no answer for a name it was asked about.
        self._unanswered = False

    @property
    def imports_may_be_private(self) -> bool:
        """Whether any package may come from a private index, so unknown imports
        could be private packages and must not be sent to PyPI."""
        return bool(self.private_index or self.index.private_index_files)

    @property
    def _asks_nobody(self) -> bool:
        """Whether this run can't ask PyPI about anything (see ``asks_nobody``)."""
        return asks_nobody(self.registry, self.private_index)

    def _files(self, only_paths: set[str] | None) -> Iterator[DependencyFile]:
        """The dependency files that are checked: all of them, or the ones in ``only_paths``.

        Never a fixture package under a test folder (see ``DependencyFile.fixture``).
        """
        return (
            file
            for file in self.index.files
            if not file.fixture and (only_paths is None or file.rel in only_paths)
        )

    def _may_ask(self, dep: Dependency) -> bool:
        """Whether a declared dependency, by itself, is one PyPI can be asked about.

        Not one from a URL, a path or a private index, not one whose ignore comment
        keeps it from being looked up (see ``may_look_up``), not a known package,
        not a package of the project's own, and not one that another file takes from
        a place of its own.
        """
        return (
            dep.validate
            and may_look_up(dep.ignored.__contains__, self._rules)
            and not self._is_known(dep.name)
            and normalize(dep.name) not in self._not_from_pypi
        )

    def _inherits(self, file: DependencyFile) -> bool:
        """Whether a private index in another project file covers this whole file."""
        return file.inherits_index and bool(self.inherited_from)

    def _held_back(self, file: DependencyFile, dep: Dependency) -> bool:
        """Whether a private index in another project file keeps ``dep`` off PyPI.

        That covers the whole file when it inherits one (see ``_inherits``), and a
        dependency alone when it is marked (see ``Dependency.inherits_index``): a
        name in ``[build-system] requires``, which the project's own index serves
        like the rest of the build, is held back by an index in any project file
        (``private_from``), whatever kind of file names it.
        """
        return self._inherits(file) or (dep.inherits_index and bool(self.private_from))

    def _public_dependencies(self, only_paths: set[str] | None) -> Iterator[_FileDependencies]:
        """Each checked file with its dependencies that PyPI can be asked about.

        A file that has none is left out. So is one that a private index elsewhere in
        the project covers.
        """
        for file in self._files(only_paths):
            public = [
                dep
                for dep in file.dependencies
                if self._may_ask(dep) and not self._held_back(file, dep)
            ]
            if public:
                yield file, public

    def _lookup_dependencies(self, only_paths: set[str] | None) -> Iterator[_FileDependencies]:
        """Each checked file with its dependencies that are looked up on PyPI."""
        return iter(()) if self.private_index else self._public_dependencies(only_paths)

    def inherited_files(self, only_paths: set[str] | None = None) -> list[str]:
        """The checked files whose dependencies were not looked up, although nothing in
        the file itself said so: a private index in another project file covers the
        whole file (see ``_inherits``). Files where only some names were held back
        are ``build_system_files``.

        Empty in a run that asks PyPI about nothing anyway.
        """
        if self._asks_nobody:
            return []
        return [
            file.rel
            for file in self._files(only_paths)
            if self._inherits(file) and any(self._may_ask(dep) for dep in file.dependencies)
        ]

    def build_system_files(self, only_paths: set[str] | None = None) -> list[str]:
        """The checked files where only the ``[build-system] requires`` were held back
        by a private index in another project file; the other dependencies of such
        a file were looked up (see ``Dependency.inherits_index``).

        Empty in a run that asks PyPI about nothing anyway.
        """
        if self._asks_nobody:
            return []
        return [
            file.rel
            for file in self._files(only_paths)
            if not self._inherits(file)
            and any(self._may_ask(dep) and self._held_back(file, dep) for dep in file.dependencies)
        ]

    def imports_in_files(self, only_paths: set[str]) -> dict[str, list[tuple[str, int, int]]]:
        """The imports that the checked dependency files hold themselves, by file.

        Each is a (module, line, column), as ``check_imports`` takes them. Only a
        notebook has any: the imports of a ``setup.py`` are collected with those of
        every other Python file. An import under an ignore comment that covers SLOP001
        was left out when the cells were read. One whose comment keeps it from being
        looked up in another way (see ``may_look_up``) is left out here. Empty unless
        the index was built with imports.
        """
        return {
            file.rel: [
                found
                for found in file.imports
                if may_look_up(
                    file.import_ignores.get(found[1:], frozenset()).__contains__, self._rules
                )
            ]
            for file in self._files(only_paths)
            if file.imports
        }

    def import_ignores(
        self, only_paths: set[str]
    ) -> dict[str, dict[tuple[int, int], frozenset[str]]]:
        """The rules that ignore comments switch off for the imports of
        ``imports_in_files``, by file and by the (line, column) of the import.

        A line of a notebook can hold a whole cell, so its ignore comments can't be
        applied by line like those of a source file: whoever filters the findings of
        ``check_imports`` needs these (see ``DependencyFile.import_ignores``).
        """
        return {
            file.rel: file.import_ignores for file in self._files(only_paths) if file.import_ignores
        }

    def notes(self, only_paths: set[str], check_imports: bool) -> list[str]:
        """What the user should know about the lookups of this run, one note each.

        ``only_paths`` is what ``check_dependencies`` got. A note says why nothing was
        looked up, why imports or the dependencies of some files were not, and which
        notebooks were too large to read. Each names the package rules that run.
        """
        notes = []
        named = " and ".join(sorted(self._rules))
        if self.private_index:
            notes.append(
                f"{named} made no PyPI lookups: a private package index is configured in "
                f"{self.private_index}, so packages missing from PyPI may be private. If that "
                "index only mirrors PyPI, set detect-private-index = false."
            )
        elif check_imports and self.imports_may_be_private:
            notes.append(
                f"{named} didn't look up imports on PyPI: "
                f"{_listed(self.index.private_index_files)} uses a private package index, so "
                "unknown imports may be private packages."
            )
        if skipped := self.inherited_files(only_paths):
            notes.append(
                f"{named} didn't look up the dependencies in {_listed(sorted(skipped))}: "
                f"{self._why_inherited(self.inherited_from)}"
            )
        if held_back := self.build_system_files(only_paths):
            notes.append(
                f"{named} didn't look up the [build-system] requires in "
                f"{_listed(sorted(held_back))}: {self._why_inherited(self.private_from)}"
            )
        if too_large := sorted(file.rel for file in self._files(only_paths) if file.too_large):
            notes.append(
                f"{named} didn't read {_listed(too_large)}: a notebook larger than "
                f"{MAX_BYTES // 2**20} MB is skipped."
            )
        return notes

    def _why_inherited(self, files: Sequence[str]) -> str:
        """The second half of a note about names that were held back.

        It names the files that set a private index, whatever kind of file they are.
        When there is none, the names were held back for one that could not be read:
        it may set an index.
        """
        unreadable = set(self.index.unreadable_index_files)
        if named := [rel for rel in files if rel not in unreadable]:
            return (
                f"a private package index is set in {_listed(named)}, so names missing "
                "from PyPI may be private packages. If that index only mirrors PyPI, set "
                "detect-private-index = false."
            )
        return (
            f"{_listed(files)} could not be read and may set a private package "
            "index, so names missing from PyPI may be private packages. Repair or exclude "
            "that file, or set detect-private-index = false."
        )

    def _lookup_names(self, name: str) -> list[str]:
        """The names to ask PyPI about for ``import name``: none if it needs no lookup.

        Every import name that reaches the registry comes from here, whether it is
        sent ahead in the batch or asked about by ``check_imports``.
        """
        if self._asks_nobody or self.index.private_index_files:
            return []
        if name not in self._candidates:
            found = _package_names(name) if self._should_lookup(name) else []
            self._candidates[name] = found
        return self._candidates[name]

    def prefetch(self, only_paths: set[str] | None = None, imports: Iterable[str] = ()) -> None:
        """Hand the registry every name the two checks will ask about, as one batch.

        ``only_paths`` is what ``check_dependencies`` will get, and ``imports`` are the
        module names ``check_imports`` will get. The batch is built by the methods the
        checks use themselves, so it never holds a name they would not send. A
        registry that takes no batch is simply asked one name at a time later.
        """
        if not isinstance(self.registry, BatchRegistry):
            return
        names = [dep.name for _, deps in self._lookup_dependencies(only_paths) for dep in deps]
        for name in dict.fromkeys(imports):
            names.extend(self._lookup_names(name))
        if names:
            self.registry.prefetch(names)

    def _exists(self, name: str) -> bool | None:
        """What the registry says about ``name``. Remembers when it could not say."""
        found = self.registry.exists(name)
        if found is None:
            self._unanswered = True
        return found

    def lookups_unanswered(self, only_paths: set[str], imports: Iterable[str]) -> bool:
        """Whether this run may have missed findings because PyPI gave no answer.

        That is so when a name was asked about and the registry could not say: the run
        is offline, PyPI could not be reached, or it sent back something unexpected.
        It is also so when nobody was asked although there was a name to ask about.
        A name that is never looked up (a known package, the standard library, the
        project's own modules, anything declared) leaves nothing open.

        ``only_paths`` and ``imports`` are what the two checks were given: the
        dependency files of the run, and the modules its files import. Whether a
        module is installed is not looked at: an offline run has no reason to, and on
        another machine it may not be.
        """
        if self._unanswered or not self._asks_nobody:
            return self._unanswered
        # Offline, every dependency was still put to the registry, which had no answer:
        # that is recorded already. With a private index, none was.
        if self.private_index and any(self._public_dependencies(only_paths)):
            return True
        # A project whose own files use a private index never has its imports looked up.
        return not self.index.private_index_files and any(
            _package_names(name) and not self._is_provided(name) for name in imports
        )

    def _risk(self, name: str) -> Risk | None:
        """Why the package ``name``, which PyPI has, is risky (SLOP002). None if it is not.

        None too when SLOP002 does not run, or when the registry has no facts.
        """
        if "SLOP002" not in self._rules or not isinstance(self.registry, FactsRegistry):
            return None
        return assess(self.registry.info(name), self._now, self._min_age)

    def check_dependencies(self, only_paths: set[str] | None = None) -> Iterator[Finding]:
        """Report declared dependencies that don't exist on PyPI, and ones that are new there.

        Nothing is reported for a file that may be a list for another tool (see
        ``DependencyFile.may_be_for_another_tool``) when PyPI has fewer of its names
        than it lacks. A list of apt or R packages looks like that. A pip file with
        one invented name among real ones does not. A name that PyPI gave no answer
        for may be missing too: it counts as lacking, so that a failed lookup can
        only make such a file quieter.
        """
        for file, deps in self._lookup_dependencies(only_paths):
            answers = [self._exists(dep.name) for dep in deps]
            not_found = len(answers) - answers.count(True)
            if file.may_be_for_another_tool and not_found > answers.count(True):
                continue
            for dep, found in zip(deps, answers, strict=True):
                if found is False and "SLOP001" in self._rules:
                    yield Finding(
                        "SLOP001",
                        dep.path,
                        dep.line,
                        dep.col,
                        f"Dependency '{dep.name}' does not exist on PyPI (possible hallucination)",
                        subject=normalize(dep.name),
                    )
                elif found and "SLOP002" not in dep.ignored and (risk := self._risk(dep.name)):
                    yield Finding(
                        "SLOP002",
                        dep.path,
                        dep.line,
                        dep.col,
                        f"Dependency '{dep.name}' {risk.text}",
                        subject=risk.subject(normalize(dep.name)),
                    )

    def _is_known(self, name: str) -> bool:
        key = normalize(name)
        return any(fnmatch.fnmatchcase(key, pattern) for pattern in self._known)

    def _is_provided(self, name: str) -> bool:
        """Whether the module comes from something the project itself names: a known
        package, Python, the project's own code or one of its own packages, or a
        declared or locked package."""
        return (
            self._is_known(name)
            or is_stdlib(name)
            or name in self.index.local_modules
            or name in IMPORT_NAMES
            or any(provides(dist, name) for dist in self._provided_by)
        )

    def _should_lookup(self, name: str) -> bool:
        """Whether an import needs a PyPI lookup: nothing local, installed or declared has it."""
        return not (self._is_provided(name) or _is_installed(name, self._installed))

    def _is_on_pypi(self, name: str) -> bool | None:
        """Whether PyPI has a package for ``import name``. None when it was not asked,
        or gave no answer.

        Cached per name; every import occurrence is still reported separately.
        """
        if name not in self._on_pypi:
            answers = [self._exists(candidate) for candidate in self._lookup_names(name)]
            if answers and all(answer is False for answer in answers):
                self._on_pypi[name] = False
            else:
                self._on_pypi[name] = True if True in answers else None
        return self._on_pypi[name]

    def check_imports(self, rel: str, imports: Iterable[tuple[str, int, int]]) -> Iterator[Finding]:
        """Report imports that no installed, declared or PyPI package provides, and
        ones whose PyPI package is new.

        ``imports`` are the (module, line, column) of the imports of the file ``rel``:
        see ``source.top_level_imports``.
        """
        for name, line, col in imports:
            found = self._is_on_pypi(name)
            if found is False and "SLOP001" in self._rules:
                yield Finding(
                    "SLOP001",
                    rel,
                    line,
                    col,
                    f"Import '{name}' is not installed, not declared, and no package with "
                    "that name exists on PyPI (possible hallucination)",
                    subject=name,
                )
            elif found and (risk := self._risk(name)):
                yield Finding(
                    "SLOP002",
                    rel,
                    line,
                    col,
                    f"Import '{name}' is not installed or declared, and the PyPI package "
                    f"with that name {risk.text}",
                    subject=risk.subject(name),
                )
