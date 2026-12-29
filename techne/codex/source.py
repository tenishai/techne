"""RepoSource — tree-sitter SourceAdapter for Codex repo indexing (techne#89).

Walks a repository, parses Python, TypeScript and Go files with tree-sitter, and
writes symbols + unresolved call/import edges to codex.db. Implements the
SourceAdapter Protocol from techne.sync.adapter.

Key design decisions
--------------------
* File-hash-scoped incremental:  sha256(bytes) is stored on every symbol row.
  On re-index, any file whose hash hasn't changed is skipped.  On change, stale
  rows are deleted scoped by FILE (not by content hash — two files with identical
  bytes share a SHA, so a hash-keyed edge delete wipes the other file's edges,
  techne#170):
  DELETE edges WHERE from_symbol IN (SELECT id FROM symbols WHERE file = ?);
  DELETE symbols WHERE file = ?;  re-parse and INSERT fresh rows.

* Unresolved edges:  v1 writes to_name (the callee name string, always known)
  and leaves to_symbol NULL + resolution_status = 'unresolved'.  A future
  resolver pass can fill those in without re-parsing any source.

* Module symbol:  every file gets a synthetic module-scope symbol
  (id = "<file>::<module>::module::0") as the from_symbol for calls/imports
  that appear outside any function or class definition.

* Lazy grammar imports:  tree_sitter_python / _typescript / _go are
  optional extras (tenish-techne[codex]).  When one is missing, a new, changed or
  forced file of that language fails and keeps its previous rows; an unchanged
  file is skipped as usual.

* Watch mode:  a watchdog Observer calls
  _index_file() on each changed file through a Debouncer.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from techne import install_spec
from techne.core.codegraph import encode_call_sites

log = logging.getLogger(__name__)

# Extensions → language tag
_EXT_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".go": "go",
    # .tsx deferred to a follow-up: it needs tree-sitter's `language_tsx()`
    # grammar. The plain typescript grammar parses JSX into ERROR nodes, which
    # silently swallow surrounding symbol/call captures — worse than honestly
    # not supporting it.
}

# Directories to skip during repo walk (covers .git, node_modules, venvs, caches).
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        "venv",
        ".venv",
        "env",
        ".env",
        # THE NAMES ABOVE ARE THE VENV DIRECTORY; THESE TWO ARE ITS CONTENTS, and
        # that difference is the whole fix (techne#604). A venv called anything
        # else — this repo's CI environments are `.venv-ci-3.12` / `.venv-ci-3.13`
        # — sails past the exact-name list and gets indexed in full.
        #
        # MEASURED on tenishai/techne after a re-index: 114,412 venv symbols
        # against 5,137 repo symbols, i.e. 96% of the graph was vendored code.
        # `codex_blast_radius` on a hook function returned 500 dependents whose
        # nearest were `_pytest/pytester.py`, `aiohttp/web.py` and
        # `huggingface_hub/cli/hf.py`; `codex_search` ranked a standard library
        # against ours. The failure is silent — a plausible symbol from
        # site-packages reads exactly like one of ours.
        #
        # Skipping the CONTENTS rather than the container catches every
        # virtualenv regardless of what its directory is called, which is
        # precisely the case that broke. Of those 114,412 symbols, 114,410 were
        # under `site-packages`.
        #
        # THE RESIDUAL IS TWO SYMBOLS and is left alone deliberately: each venv's
        # `bin/activate_this.py`. Adding prefix matching for `venv*`/`.venv*`
        # would be new machinery serving 0.002% of the measured problem, and
        # naming `.venv-ci-3.12` explicitly would be the hand-kept list this repo
        # has rejected repeatedly (techne#1022).
        "site-packages",
        "dist-packages",
        "build",
        "dist",
        "target",
        ".idea",
        ".vscode",
    }
)

#: Directories skipped for ONE language only (techne#1284). `vendor/` holds Go's
#: vendored dependencies, and `go build` ignores `testdata/`, whose .go files are
#: often deliberately invalid fixtures. Neither name can go in `_SKIP_DIRS`: a
#: Python or TypeScript repo may keep real code under `vendor/`, and
#: `sweep_excluded_rows` would purge it from every existing index.
_LANGUAGE_SKIP_DIRS: dict[str, frozenset[str]] = {
    "go": frozenset({"vendor", "testdata"}),
}


def _language_skipped(rel_parts: tuple[str, ...], language: str | None) -> bool:
    """True if a file of *language* sits under a directory skipped for it."""
    skip = _LANGUAGE_SKIP_DIRS.get(language or "")
    return bool(skip) and any(part in skip for part in rel_parts[:-1])


# ---------------------------------------------------------------------------
# Grammar / parser cache
# ---------------------------------------------------------------------------


class _GrammarCache:
    """Lazy-load and cache tree-sitter Language + Parser objects per language."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._langs: dict[str, object] = {}
        self._parsers: dict[str, object] = {}
        self._queries: dict[str, object] = {}

    def get(self, language: str):
        """Return (Language, Parser, Query) for *language*, or None if unavailable."""
        with self._lock:
            if language not in self._langs:
                self._load(language)
            lang = self._langs.get(language)
            if lang is None:
                return None
            return lang, self._parsers[language], self._queries[language]

    def forget_failures(self) -> None:
        """Let a language whose grammar failed to load be tried again. Kept until the
        caller asks: a walk asks once, so it reports a broken grammar once, and the
        watcher asks at every edit, so it picks up one installed while it runs."""
        with self._lock:
            for language in [name for name, lang in self._langs.items() if lang is None]:
                del self._langs[language]

    def _load(self, language: str) -> None:
        try:
            from tree_sitter import Language, Parser, Query, QueryCursor  # noqa: F401

            if language == "python":
                import tree_sitter_python as tsp

                lang = Language(tsp.language())
            elif language == "typescript":
                import tree_sitter_typescript as tsts

                lang = Language(tsts.language_typescript())
            elif language == "go":
                import tree_sitter_go as tsg

                lang = Language(tsg.language())
            else:
                self._langs[language] = None
                return

            # Load .scm file
            scm_path = Path(__file__).parent / "queries" / f"{language}.scm"
            pattern = scm_path.read_text(encoding="utf-8")
            # Strip comment lines before passing to the query compiler.
            clean = "\n".join(
                line for line in pattern.splitlines() if not line.strip().startswith(";")
            )

            # tree-sitter 0.26 removed the deprecated Language.query(); the
            # Query(language, source) constructor is the forward-compatible API
            # (works on 0.25 and 0.26). See #263 follow-up / CI red on 0.26.0.
            query = Query(lang, clean)

            parser = Parser(lang)
            self._langs[language] = lang
            self._parsers[language] = parser
            self._queries[language] = query
            log.debug("codex_grammar_loaded language=%s", language)
        except ImportError:
            log.warning(
                "codex_grammar_unavailable language=%s (pip install '%s')",
                language,
                install_spec("codex"),
            )
            self._langs[language] = None
        except Exception:
            log.exception("codex_grammar_load_failed language=%s", language)
            self._langs[language] = None


_GRAMMAR = _GrammarCache()

#: What `codex index`, `index-all` and `watch` index when `--language` is not given.
DEFAULT_LANGUAGES: tuple[str, ...] = ("python", "typescript", "go")


# ---------------------------------------------------------------------------
# Extraction helpers
# ---------------------------------------------------------------------------


#: Every symbol kind the indexer writes to ``symbols.kind``. ``module`` is the
#: synthetic per-file anchor; the rest come from the ``.scm`` captures below.
#: ``tests/test_codex_source.py`` indexes a fixture holding one of each and
#: asserts every kind here is actually emitted (issue #859).
CODEX_KINDS: tuple[str, ...] = ("module", "function", "method", "class", "interface")

#: The ``.scm`` capture names that open a symbol definition, in pick order.
_SYMBOL_CAPTURES: tuple[str, ...] = (
    "symbol.function",
    "symbol.class",
    "symbol.method",
    "symbol.interface",
)


def _is_method_python(fn_node) -> bool:
    """True if a Python function_definition node is a method (inside a class body).

    A decorated method's parent is `decorated_definition` (whose parent is the
    class `block`), so hop through it — else @property/@staticmethod methods get
    mis-classified as plain functions.
    """
    p = fn_node.parent
    if p is not None and p.type == "decorated_definition":
        p = p.parent
    return (
        p is not None
        and p.type == "block"
        and p.parent is not None
        and p.parent.type == "class_definition"
    )


def _find_enclosing_symbol(byte_pos: int, spans: list[tuple[int, int, str]]) -> str | None:
    """Return the id of the innermost symbol span that contains *byte_pos*."""
    best: str | None = None
    best_size = float("inf")
    for start, end, sid in spans:
        if start <= byte_pos <= end:
            size = end - start
            if size < best_size:
                best_size = size
                best = sid
    return best


#: Prefixes that mark a TypeScript specifier as UNRESOLVABLE BY THIS PARSER.
#: Each names a path this resolver cannot follow, for the same reason:
#:   "."  relative to the IMPORTING FILE, whose position the parser lacks
#:   "@"  a scoped package, or a tsconfig `paths` alias
#:   "$"  a Vite / SvelteKit alias — `$lib/queries` maps to `./src/lib/queries`
#:        via tsconfig `paths` and vite `resolve.alias`, neither of which is read
#:
#: `$` WAS MISSING AND IT COST A FALSE FACT ON REAL CODE. Found 2026-08-31 by
#: indexing tenishai/ladon — the first repo with real TypeScript this resolver
#: had ever run on — where `ui/src/main.ts` importing `setApiClient` from
#: `$lib/queries` was asserted `external`, i.e. "no symbol in this repo can be
#: it", about `ui/src/lib/queries.ts:23`. Seven rounds of hand-built fixtures
#: never produced it because nobody thought of `$`, which is exactly what a
#: fixture cannot do: it can only contain the cases its author already knows.
#: A bare specifier is deliberately NOT in this set — that one resolves through
#: node_modules and is handled by the builtin guard and the workspace cost.
_TS_ALIAS_SIGILS = (".", "@", "$")


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _call_qualifier(callee_node) -> str | None:
    """What a call site's callee hangs off, for ``edges.call_sites`` (techne#1284).

    None for a bare call (`f()`), the operand's name when it is a plain
    identifier (`store.Get()` -> "store", `self.f()` -> "self"), and "*" for any
    other operand (`s.db.Get()`, `f().g()`, `this.x()`), which no resolver can
    place without types. Read from the same parent `bare_call` reads: the field
    is `operand` in Go's selector_expression and `object` in Python's attribute
    and TypeScript's member_expression.
    """
    parent = callee_node.parent
    if parent is None or parent.type in ("call", "call_expression"):
        return None
    obj = parent.child_by_field_name("operand") or parent.child_by_field_name("object")
    if obj is not None and obj.type == "identifier":
        return _text(obj)
    return "*"


def go_default_package_name(import_path: str) -> str:
    """The name an unaliased Go import binds, by the usual convention.

    The last path element, skipping a major-version element (`.../redis/v9` binds
    `redis`) and dropping a gopkg.in version suffix (`gopkg.in/yaml.v3` binds
    `yaml`). It is a convention, not a rule: the package clause decides, and a
    repo `github.com/x/go-foo` holding `package foo` breaks it. The resolver
    corrects it for in-repo packages, whose clause it has read; for others a
    wrong guess only leaves a call unresolved rather than external.
    """
    parts = [p for p in import_path.split("/") if p]
    if len(parts) > 1 and parts[-1][:1] == "v" and parts[-1][1:].isdigit():
        parts = parts[:-1]
    last = parts[-1] if parts else import_path
    head, dot, tail = last.rpartition(".v")
    if dot and head and tail.isdigit():
        last = head
    return last


def _go_receiver_type(method_node) -> str | None:
    """`*Server` for `func (s *Server) Serve()`, or None if it cannot be read."""
    recv = method_node.child_by_field_name("receiver")
    if recv is None:
        return None
    for child in recv.named_children:
        if child.type == "parameter_declaration":
            typ = child.child_by_field_name("type")
            if typ is not None:
                return _text(typ)
    return None


def _go_package_name(root) -> str | None:
    """The name in a Go file's `package` clause, or None."""
    for child in root.named_children:
        if child.type == "package_clause":
            for sub in child.named_children:
                if sub.type == "package_identifier":
                    return _text(sub)
    return None


def _extract_import_names(node, language: str, *, with_orig: bool = False) -> list[tuple]:
    """Pull the imported names out of an import node, each with its SOURCE MODULE.

    Returns ``(name, module)`` pairs (techne#679). ``module`` is the dotted path a
    name was imported FROM, and is ``None`` for a plain ``import x``:

        import os                  -> ("os",   None)
        import a.b.c               -> ("c",    None)
        import json as j           -> ("j",    None)
        from pathlib import Path   -> ("Path", "pathlib")
        from a.b import c as d     -> ("d",    None)   (see below; with_orig gives
                                      ("d", "a.b", "c"))

    The ``None`` is load-bearing, not a placeholder: it is what distinguishes a
    module brought into scope from a name brought out of one. Before this pair
    the two were both a bare string, so 890 distinct ``to_name`` values on the
    live index mixed ``os`` and ``techne`` (modules) with ``Config`` and ``Enum``
    (names) with nothing to tell them apart — and a call to ``Config`` could not
    be tied back to the module that supplied it.

    The NAME is the binding as it appears in the importing scope, so an alias
    wins: after ``import json as j`` the callable in scope is ``j``, and
    recording ``json`` would not match any call site.

    BUT IN THE PAIR FORM AN ALIASED from-IMPORT RECORDS NO MODULE. The name and the module are
    correct individually and wrong together: `resolve_edges_by_import` looks the
    BOUND name up inside the SOURCE module, and after
    ``from a.b import real as helper`` module ``a.b`` has no ``helper``. The
    original name is stored nowhere in a pair, so the pair cannot be resolved
    truthfully and the honest binding is none at all.

    ``with_orig=True`` STORES IT (techne#1164). Each item becomes ``(name,
    module, orig)``: a renaming alias keeps its module and carries the name it
    imported (``from a.b import real as helper`` -> ``("helper", "a.b",
    "real")``), so the resolver can ask ``a.b`` for ``real``. ``orig`` is None
    for every other form. The indexer passes it; the pair form is unchanged for
    every other caller.
    """
    names: list[tuple[str, str | None]] = []
    # bound name -> (module, original name), for renaming aliases only.
    renamed: dict[str, tuple[str | None, str]] = {}
    if language == "python":
        node_type = node.type
        if node_type == "import_statement":
            # import foo, import foo as bar, import a.b.c
            for child in node.children:
                if child.type == "dotted_name":
                    # last identifier is the usable name
                    idents = [c for c in child.children if c.type == "identifier"]
                    if idents:
                        names.append((idents[-1].text.decode("utf-8", errors="replace"), None))
                elif child.type == "aliased_import":
                    # import json as j → the alias (j) is what's in scope
                    alias_node = child.child_by_field_name("alias")
                    if alias_node:
                        names.append((alias_node.text.decode("utf-8", errors="replace"), None))
                    else:
                        # no alias — use the module's last component
                        dotted = child.child_by_field_name("name")
                        if dotted:
                            idents = [c for c in dotted.children if c.type == "identifier"]
                            if idents:
                                names.append(
                                    (idents[-1].text.decode("utf-8", errors="replace"), None)
                                )
        elif node_type == "import_from_statement":
            # from foo.bar import baz, qux
            # The module is the dotted_name BEFORE the `import` keyword; every
            # name after it is bound FROM that module. The `in_names` flip is
            # what separates the two, so the module capture must read the same
            # children in the same pass rather than re-walking.
            in_names = False
            module: str | None = None
            for child in node.children:
                if child.type == "import":
                    in_names = True
                    continue
                if not in_names:
                    # `from . import x` / `from .. import y` — a relative import
                    # has no dotted_name here, only import_prefix dots. Left as
                    # None: a relative module cannot be resolved to a repo path
                    # without the importing file's own package position, which
                    # this function does not have. Deliberately not guessed.
                    if child.type == "dotted_name":
                        module = child.text.decode("utf-8", errors="replace")
                    continue
                if child.type == "dotted_name":
                    idents = [c for c in child.children if c.type == "identifier"]
                    if idents:
                        names.append((idents[-1].text.decode("utf-8", errors="replace"), module))
                elif child.type == "aliased_import":
                    alias_node = child.child_by_field_name("alias")
                    if alias_node:
                        # A RENAMING ALIAS LOSES THE MODULE (techne#679, Prudence
                        # r3 Critical 1). `to_name` is the name in the IMPORTING
                        # scope, which is what a call site matches — but the
                        # resolver then asks the source module for a symbol by
                        # that same name, and after `from a.b import real as
                        # helper` module `a.b` has no `helper`. Usually that
                        # misses and a miss is free; when it HITS it binds the
                        # call to an unrelated symbol and stamps it
                        # `import_resolved`, the status that survives
                        # `include_inferred=False`.
                        #
                        # `X as X` IS NOT A RENAME AND KEEPS ITS MODULE. The
                        # re-export idiom (`from .m import Thing as Thing`, which
                        # is how a module marks a name as public re-export for
                        # type checkers) binds the SAME name it imported, so the
                        # lookup asks the right question and the binding is a
                        # true fact. Dropping it cost 4 resolutions on this repo
                        # across 62 such imports — measured by A/B on one tree
                        # with this one line toggled, after an earlier version of
                        # this fix refused every alias indiscriminately. (An
                        # earlier annotation here said 58 resolutions; that was a
                        # regex count of imports, not an A/B of resolutions, and
                        # it disagreed with the card in the same commit.)
                        alias = alias_node.text.decode("utf-8", errors="replace")
                        orig_node = child.child_by_field_name("name")
                        orig = None
                        if orig_node is not None:
                            idents = [c for c in orig_node.children if c.type == "identifier"]
                            orig = (
                                idents[-1].text.decode("utf-8", errors="replace")
                                if idents
                                else orig_node.text.decode("utf-8", errors="replace")
                            )
                        names.append((alias, module if alias == orig else None))
                        # No module, no rename record: a relative `from . import
                        # x as y` stays unbound, and `to_orig` never appears
                        # without the module it is looked up in (Prudence, #1165).
                        if module is not None and orig is not None and alias != orig:
                            renamed[alias] = (module, orig)
                    else:
                        dotted = child.child_by_field_name("name")
                        if dotted:
                            idents = [c for c in dotted.children if c.type == "identifier"]
                            if idents:
                                names.append(
                                    (idents[-1].text.decode("utf-8", errors="replace"), module)
                                )
    elif language == "typescript":
        # import { X, Y } from 'z'; import X from 'z'; import * as X from 'z'
        # EVERY TS import form carries its source, unlike Python — there is no
        # module-only form. The source is a quoted string node; the quotes are
        # stripped so a BARE specifier ('react', 'pkg/sub') matches the dotted
        # shape Python produces and one resolver can read both.
        #
        # A RELATIVE OR ALIASED SPECIFIER IS LEFT UNBOUND, deliberately, and for
        # the identical reason `from . import x` is (techne#679, Prudence r1
        # Critical 2). './util' is a path relative to the IMPORTING FILE, and
        # this parser does not have that file's position; '@/x' is a tsconfig
        # path alias whose meaning lives in a config this parser does not read.
        # Passing either through as a module is worse than passing nothing:
        # `_module_candidates` maps '.' to '/', so './util' becomes '//util.ts',
        # which matches no repo-relative path and lands the edge in `external` —
        # a row asserting as FACT that no symbol in this repo can be the callee,
        # about a file sitting in the index. Relative specifiers are how
        # essentially every in-repo TS import is written, so that mistake is the
        # common case, not the edge case. NULL here leaves the edge honestly
        # `unresolved` until something can resolve it properly.
        module = None
        src = node.child_by_field_name("source")
        if src is not None:
            spec = src.text.decode("utf-8", errors="replace").strip("\"'`")
            module = None if spec.startswith(_TS_ALIAS_SIGILS) else spec
        for child in node.children:
            if child.type == "import_clause":
                for sub in child.children:
                    if sub.type == "identifier":
                        names.append((sub.text.decode("utf-8", errors="replace"), module))
                    elif sub.type == "named_imports":
                        for spec in sub.children:
                            if spec.type == "import_specifier":
                                alias = spec.child_by_field_name("alias")
                                nm = spec.child_by_field_name("name")
                                target = alias or nm
                                if target:
                                    # A RENAMING alias drops the module; `X as X`
                                    # keeps it. Same rule as Python above.
                                    bound = target.text.decode("utf-8", errors="replace")
                                    orig = (
                                        nm.text.decode("utf-8", errors="replace")
                                        if nm is not None
                                        else bound
                                    )
                                    names.append((bound, module if bound == orig else None))
                                    if module is not None and bound != orig:
                                        renamed[bound] = (module, orig)
                    elif sub.type == "namespace_import":
                        ident = next((c for c in sub.children if c.type == "identifier"), None)
                        if ident:
                            names.append((ident.text.decode("utf-8", errors="replace"), module))
    elif language == "go":
        # import "x/store"; import st "x/store"; import _ "x/driver"; import . "x/dsl"
        # The bound name is a PACKAGE, never the called function: `store.Get()`
        # calls `Get`, so Go call edges are bound through `call_sites`
        # qualifiers by `resolve_go_edges`, not through the (file, name) binding
        # the Python and TypeScript passes use. `to_module` is the full import
        # path. A blank import binds nothing, and a dot import binds every
        # exported name of the package with no qualifier; both are left out, so
        # calls through a dot import stay unresolved.
        path_node = node.child_by_field_name("path")
        if path_node is not None:
            path = _text(path_node).strip("\"`")
            name_node = node.child_by_field_name("name")
            if name_node is None:
                names.append((go_default_package_name(path), path))
            elif name_node.type == "package_identifier":
                names.append((_text(name_node), path))
    if not with_orig:
        return names
    return [(n, *renamed[n]) if m is None and n in renamed else (n, m, None) for n, m in names]


def _parse_file(
    file_path: Path,
    language: str,
    file_str: str,
    file_hash: str,
    source_bytes: bytes,
) -> tuple[list[dict], list[dict]]:
    """Parse *file_path* and return (symbols, edges).

    symbols: list of dicts ready for codegraph.add_symbol
    edges:   list of dicts ready for codegraph.add_edge
    """
    result = _GRAMMAR.get(language)
    if result is None:
        log.debug("codex_skip_no_grammar file=%s language=%s", file_path, language)
        return [], []

    lang, parser, query = result

    from tree_sitter import QueryCursor

    tree = parser.parse(source_bytes)
    root = tree.root_node

    total_lines = source_bytes.count(b"\n") + 1
    module_sym_id = f"{file_str}::<module>::module::0"

    symbols: list[dict] = []
    edges: list[dict] = []

    # Always emit the module-level symbol (anchor for module-scope calls/imports).
    symbols.append(
        {
            "id": module_sym_id,
            "file": file_str,
            "name": "<module>",
            "kind": "module",
            # Go's package clause rides here (techne#1284): a package is a
            # directory plus this name, and `resolve_go_edges` reads it to
            # group files into packages and to learn what an in-repo import binds.
            "signature": (
                f"package {pkg}"
                if language == "go" and (pkg := _go_package_name(root))
                else None
            ),
            "span": f"0:{total_lines}",
            "language": language,
            "file_hash": file_hash,
        }
    )

    # Run the combined query; categorize matches by capture name.
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        cursor = QueryCursor(query)
        matches = cursor.matches(root)

    # Collect symbol definitions: build spans for enclosing-symbol lookup.
    # spans: list of (start_byte, end_byte, symbol_id)
    spans: list[tuple[int, int, str]] = [(root.start_byte, root.end_byte, module_sym_id)]

    call_matches: list[tuple] = []  # deferred for after symbols are collected
    import_matches: list[tuple] = []  # deferred for after symbols are collected

    for _pattern_idx, caps in matches:
        # Symbol definition. One tuple drives both the entry test and the kind pick
        # (issue #859): the entry test used to name three captures while the pick
        # named four, so every `symbol.interface` match fell through and TypeScript
        # interfaces were never written.
        kind_key = next((k for k in _SYMBOL_CAPTURES if k in caps), None)
        if kind_key is not None:
            def_nodes = caps[kind_key]
            name_nodes = caps.get("symbol.name", [])
            for def_node, name_node in zip(def_nodes, name_nodes):
                name_str = name_node.text.decode("utf-8", errors="replace")
                start_line = def_node.start_point[0] + 1  # 1-indexed
                end_line = def_node.end_point[0] + 1

                # Determine kind
                if kind_key == "symbol.function":
                    is_method = language == "python" and _is_method_python(def_node)
                    kind = "method" if is_method else "function"
                elif kind_key == "symbol.class":
                    kind = "class"
                elif kind_key == "symbol.method":
                    kind = "method"
                elif kind_key == "symbol.interface":
                    kind = "interface"
                else:
                    kind = "function"

                sym_id = f"{file_str}::{name_str}::{kind}::{start_line}"
                if kind == "interface":
                    sig = f"interface {name_str}"
                elif language == "go":
                    if kind == "class":
                        sig = f"type {name_str} struct"
                    elif kind == "method":
                        recv = _go_receiver_type(def_node)
                        sig = f"func ({recv or '?'}) {name_str}(...)"
                    else:
                        sig = f"func {name_str}(...)"
                elif language == "python":
                    sig = f"def {name_str}(...)"
                else:
                    sig = f"function {name_str}(...)"
                symbols.append(
                    {
                        "id": sym_id,
                        "file": file_str,
                        "name": name_str,
                        "kind": kind,
                        "signature": sig,
                        "span": f"{start_line}:{end_line}",
                        "language": language,
                        "file_hash": file_hash,
                    }
                )
                spans.append((def_node.start_byte, def_node.end_byte, sym_id))

        # Calls — defer until symbols are all collected.
        elif "call.callee" in caps:
            call_matches.append(caps)

        # Imports — defer similarly.
        elif "import.range" in caps:
            import_matches.append(caps)

    # Emit call edges.
    seen_edges: set[tuple[str, str, str]] = set()
    call_edges: dict[tuple[str, str, str], dict] = {}
    # CALL SITES, KEPT PER ROW (techne#1284). The edge key collapses every call
    # from one caller to one name onto one row, so seven `NewSubscriber(...)`
    # calls inside one function were one edge with no line: `callers` could say
    # WHICH functions call it, never how many sites or where. Each row now
    # carries its sites as (line, qualifier); see `_call_qualifier`.
    sites: dict[tuple[str, str, str], set[tuple[int, str | None]]] = {}
    for caps in call_matches:
        callee_nodes = caps.get("call.callee", [])
        range_nodes = caps.get("call.range", [])
        for callee_node, call_node in zip(callee_nodes, range_nodes):
            callee_name = callee_node.text.decode("utf-8", errors="replace")
            enclosing = _find_enclosing_symbol(call_node.start_byte, spans)
            from_sym = enclosing or module_sym_id
            key = (from_sym, callee_name, "call")
            # BARE vs ATTRIBUTE (techne#940). Both query patterns capture the callee
            # as `@call.callee`, and the edge key has no room for the difference, so
            # `f()` and `x.f()` from one caller land on ONE row. A bare identifier's
            # parent is the call node itself; an attribute's parent is the
            # attribute / member_expression. Recorded as "at least one bare site",
            # because that is what makes a same-file `def f` a real dependency.
            parent = callee_node.parent
            bare = int(parent is not None and parent.type in ("call", "call_expression"))
            sites.setdefault(key, set()).add(
                (callee_node.start_point[0] + 1, _call_qualifier(callee_node))
            )
            if key not in seen_edges:
                seen_edges.add(key)
                edge = {
                    "from_symbol": from_sym,
                    "to_name": callee_name,
                    "kind": "call",
                    "src_file_hash": file_hash,
                    "bare_call": bare,
                }
                call_edges[key] = edge
                edges.append(edge)
            elif bare:
                call_edges[key]["bare_call"] = 1
    for key, edge in call_edges.items():
        edge["call_sites"] = encode_call_sites(sites.get(key, ()))

    # Emit import edges (from the module symbol).
    for caps in import_matches:
        imp_nodes = caps.get("import.range", [])
        for imp_node in imp_nodes:
            for name, to_module, to_orig in _extract_import_names(
                imp_node, language, with_orig=True
            ):
                # KEY EXCLUDES to_module ON PURPOSE — it mirrors the table's
                # PRIMARY KEY (from_symbol, to_name, kind). Two imports binding
                # the same name in one module is a shadow, not two edges: after
                # `from a import x` then `from b import x`, the name `x` refers
                # to b's, so first-write-wins here would record the wrong one.
                # Later bindings therefore REPLACE the module rather than being
                # skipped, matching the language's own scoping.
                key = (module_sym_id, name, "import")
                if key in seen_edges:
                    for e in edges:
                        if (
                            e["kind"] == "import"
                            and e["from_symbol"] == module_sym_id
                            and e["to_name"] == name
                        ):
                            e["to_module"] = to_module
                            e["to_orig"] = to_orig
                            break
                    continue
                seen_edges.add(key)
                edges.append(
                    {
                        "from_symbol": module_sym_id,
                        "to_name": name,
                        "kind": "import",
                        "src_file_hash": file_hash,
                        "to_module": to_module,
                        "to_orig": to_orig,
                    }
                )

    return symbols, edges


class IndexFailure(Exception):
    """Raised by _index_file_checked when one file could not be indexed.

    Exists because the old contract could not express failure: _index_file
    returns a symbol count, and 0 means BOTH "unchanged, nothing to do" and
    "blew up and rolled back". 461 files failed to index in a single run of this
    repo while the run exited 0 (techne#610). A caller that wants to report
    honestly needs the two apart.
    """


def _index_file(db_path: Path, file_path: Path, repo_root: Path, *, force: bool = False) -> int:
    """Parse and index *file_path* into codex.db. Returns symbol count (0 = skipped).

    Incremental: reads the current file hash from the symbols table.  If the
    file is unchanged, returns 0 immediately.  On change or first-time index:
    deletes old symbols + edges for this file, inserts fresh rows.

    ``force`` BYPASSES THE UNCHANGED-FILE SKIP, and exists because the skip is
    keyed on the FILE, not on what we extracted from it (techne#864). A schema
    version that adds a parse-derived column leaves every existing row NULL for
    it, and no file has changed, so a normal re-index re-parses nothing and the
    new column stays empty forever while `index` reports success. The bytes are
    the same; the QUESTION we ask of them is not.
    """
    from techne.core.stores import plain_connect

    language = _EXT_LANGUAGE.get(file_path.suffix.lower())
    if language is None:
        return 0

    try:
        source_bytes = file_path.read_bytes()
    except OSError as exc:
        log.warning("codex_read_error file=%s err=%s", file_path, exc)
        return 0

    file_hash = hashlib.sha256(source_bytes).hexdigest()

    try:
        file_str = str(file_path.relative_to(repo_root))
    except ValueError:
        file_str = str(file_path)

    conn = plain_connect(db_path)
    try:
        # Fast path: file unchanged.
        existing = conn.execute(
            "SELECT file_hash FROM symbols WHERE file = ? LIMIT 1", (file_str,)
        ).fetchone()
        if existing and existing[0] == file_hash and not force:
            return 0
        # A changed file we can't parse keeps its old rows, so it is a failure, not a
        # file with no symbols (issue #1254).
        if _GRAMMAR.get(language) is None:
            raise IndexFailure(f"{file_path}: no {language} grammar")

        # Delete stale data for THIS file. Scope edge deletion by the file's symbols,
        # NOT by content hash: two files with identical bytes share a SHA, so a
        # hash-keyed delete would wipe the OTHER file's edges (techne#170). An edge's
        # owning file is its from_symbol's file, so delete edges whose from_symbol is
        # one of this file's (about-to-be-replaced) symbols — before the symbols go.
        if existing:
            conn.execute(
                "DELETE FROM edges WHERE from_symbol IN (SELECT id FROM symbols WHERE file = ?)",
                (file_str,),
            )
            # INBOUND edges are the other half, and leaving them out is what made a
            # re-index fail with FOREIGN KEY on any file something RESOLVED calls into
            # (techne#610). `edges.to_symbol` is also REFERENCES symbols(id), and those
            # rows belong to OTHER files, so they are not ours to delete — the call is
            # still a true fact, only its resolved target is being replaced. Unresolve
            # them and let the re-insert re-resolve, mirroring what the v3 migration
            # does for the same asymmetry (#605).
            #
            # A plain walk never hits this: fresh edges leave to_symbol NULL and NULL
            # does not constrain. It needs a resolver pass to have populated it — and
            # then it selects for exactly the symbols that matter, because a file fails
            # to re-index PRECISELY BECAUSE something calls into it. The better
            # connected a module is, the more certainly it went stale.
            conn.execute(
                "UPDATE edges SET to_symbol = NULL, resolution_status = 'unresolved' "
                "WHERE to_symbol IN (SELECT id FROM symbols WHERE file = ?)",
                (file_str,),
            )
        conn.execute("DELETE FROM symbols WHERE file = ?", (file_str,))
        # NB: deliberately no commit here — delete + re-insert share one
        # transaction. A parse that yields nothing (or raises) rolls back the
        # deletes via finally/close, so the file keeps its prior good rows
        # rather than briefly "vanishing" from the graph.

        # Parse.
        symbols, edges = _parse_file(file_path, language, file_str, file_hash, source_bytes)
        if not symbols:
            return 0

        # Bulk-insert symbols.
        conn.executemany(
            """INSERT OR REPLACE INTO symbols
               (id, file, name, kind, signature, span, language, file_hash)
               VALUES (:id, :file, :name, :kind, :signature, :span, :language, :file_hash)""",
            symbols,
        )
        # Bulk-insert edges.
        if edges:
            # NORMALISED HERE, NOT AT EVERY EMISSION SITE (techne#679). Only
            # import edges carry `to_module`; call and def-use edges never do,
            # and `executemany` with named parameters raises on the first dict
            # missing a key rather than substituting NULL. Defaulting once at
            # the boundary means a new edge kind added later cannot break the
            # insert by forgetting a field that does not apply to it.
            for e in edges:
                e.setdefault("to_module", None)
                e.setdefault("bare_call", None)
                e.setdefault("to_orig", None)
                e.setdefault("call_sites", None)
            conn.executemany(
                """INSERT OR IGNORE INTO edges
                   (from_symbol, to_name, kind, src_file_hash, resolution_status, to_module,
                    bare_call, to_orig, call_sites)
                   VALUES (:from_symbol, :to_name, :kind, :src_file_hash, 'unresolved',
                           :to_module, :bare_call, :to_orig, :call_sites)""",
                edges,
            )
        conn.commit()
        log.debug("codex_indexed file=%s symbols=%d edges=%d", file_str, len(symbols), len(edges))
        return len(symbols)

    except IndexFailure:
        raise  # the grammar cache already logged why, once
    except Exception as exc:
        log.exception("codex_index_failed file=%s", file_path)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        # Best-effort per file is still the right posture — one unparseable file
        # must not abort a whole-repo walk. What changes is that the failure is now
        # RECOVERABLE INFORMATION rather than an indistinguishable 0: the rollback
        # leaves the file's PREVIOUS rows in place, so a silent 0 here means the
        # edit never entered the graph while the run reported success.
        raise IndexFailure(str(file_path)) from exc
    finally:
        conn.close()


def _walk_repo(
    root: Path,
    languages: set[str],
    *,
    onerror: Callable[[OSError], None] | None = None,
    on_symlink_dir: Callable[[Path], None] | None = None,
) -> Iterator[Path]:
    """Yield source files under *root*, skipping ignored directories.

    THE CALLBACKS EXIST BECAUSE THE OLD WALK COULD NOT FAIL OUT LOUD (techne#599).
    This was `root.rglob("*")`, and `rglob` swallows per-directory errors
    internally: an unreadable directory simply DROPS OUT of the walk — no
    exception, no signal. `_unindexed_count` guarded it with `except OSError` and
    documented a degraded result on failure; that handler was dead code, so a
    `chmod 000` directory holding the sought symbol vanished from enumeration
    while `coverage` still said "complete" and the caller asserted "This is
    genuine absence" with the symbol physically on disk.

    `onerror` receives per-directory OSErrors (unreadable/vanished directories);
    `on_symlink_dir` receives symlinked directories, which are NOT descended into
    — the same as before, but now observable rather than an unrecorded hole.
    Indexing ignores both by default, which keeps its long-standing best-effort
    behaviour; only callers that make a POSITIVE claim about completeness need to
    care, and now they can.

    os.walk rather than rglob also prunes `_SKIP_DIRS` before descending instead
    of walking a venv and discarding it afterwards.
    """
    exts = {ext for ext, lang in _EXT_LANGUAGE.items() if lang in languages}
    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=False):
        here = Path(dirpath)
        # Skip ignored dirs by the path RELATIVE to the repo root. Testing
        # path.parts would also match the repo's own ancestors (a repo under
        # ~/build/ or a monorepo under target/), silently yielding zero files.
        try:
            rel_parts = here.relative_to(root).parts
        except ValueError:  # pragma: no cover — os.walk stays under root
            continue
        if any(part in _SKIP_DIRS for part in rel_parts):
            dirnames[:] = []
            continue
        # Prune in place so os.walk never descends into them at all.
        kept = []
        for d in dirnames:
            if d in _SKIP_DIRS:
                continue
            if (here / d).is_symlink():
                # Not followed — unchanged from rglob — but no longer silent.
                if on_symlink_dir is not None:
                    on_symlink_dir(here / d)
                continue
            kept.append(d)
        dirnames[:] = kept
        for name in filenames:
            path = here / name
            suffix = path.suffix.lower()
            if suffix not in exts or _language_skipped(
                (*rel_parts, name), _EXT_LANGUAGE.get(suffix)
            ):
                continue
            if path.is_file():
                yield path


def _paths_are_case_insensitive(root: Path) -> bool:
    """Whether *root*'s filesystem folds case, probed rather than assumed.

    macOS defaults to case-insensitive and Linux does not, but either can be
    mounted the other way, so `sys.platform` is the wrong question. Used only to
    decide whether two stored path strings can name one file (techne#872 r3).
    Probing costs one `os.path.exists` and errs toward case-SENSITIVE, which is
    the safe direction: it keeps a debt rather than discharging one.
    """
    # Probe the ROOT, which is known to exist — an earlier version probed a
    # made-up filename, so both spellings were absent and it always answered
    # "case-sensitive". A probe that cannot return True is not a probe.
    try:
        swapped = str(root).swapcase()
        if swapped == str(root):  # no cased characters to test with
            return False
        return os.path.exists(root) and os.path.samefile(root, swapped)
    except OSError:  # pragma: no cover — probe must never break an index
        return False


def _is_excluded_stored_path(file_str: str, repo_root: Path) -> bool:
    """True if a STORED ``symbols.file`` names a path `_walk_repo` would now skip.

    Mirrors the walk's rule rather than restating it: relativise first, then match
    exact case-sensitive segments. `_index_file` stores repo-relative paths and
    falls back to absolute when `relative_to` fails, so both shapes turn up here.
    An absolute path outside the repo is declined rather than guessed at — it is
    not this walker's to judge.
    """
    path = Path(file_str)
    if path.is_absolute():
        try:
            path = path.relative_to(repo_root)
        except ValueError:
            return False
    if any(part in _SKIP_DIRS for part in path.parts):
        return True
    return _language_skipped(path.parts, _EXT_LANGUAGE.get(path.suffix.lower()))


def sweep_excluded_rows(db_path: Path, repo_root: Path) -> int:
    """Delete stored rows the CURRENT skip list excludes. Returns the count (#613).

    THIS IS WHERE SKIP-LIST ENFORCEMENT BELONGS, and putting it in a migration was
    the mistake. Indexing is incremental and its only DELETE is scoped to the file
    being re-indexed, so rows for files the walker no longer visits are never
    revisited: nothing walks them, so nothing removes them. `_codex_v2_to_v3` fixed
    that ONCE, for the entries `_SKIP_DIRS` held at v3 — but a migration step runs
    exactly once, when `user_version` moves 2→3.

    MEASURED, NOT CONSTRUCTED (#613): a db stamped v3 by a review worktree running
    the PR code, then re-indexed from a tree that predated the skip-list change,
    came back holding 114,410 vendored symbols with `user_version = 3`. The purge
    can never fire again, and `index_freshness` reports `stale: 0, coverage:
    "complete"` over those rows because the files genuinely are present and
    unchanged on disk. They are not stale. They should not be there. That is the
    self-certifying state of #604 reached by a second route.

    Running the check on every full index makes a skip-list change self-healing:
    `_SKIP_DIRS` has already changed twice, and under the old design each change
    needed its own migration.

    DELIBERATELY NOT FAIL-SAFE. Every other optional step in `initial_walk` (the
    `repo_root` persist) degrades to a warning, and this one does not, because a
    sweep that fails quietly returns the caller to precisely the silent pollution
    it exists to end — a db that looks healed and is not. Loud beats tidy here.
    """
    from techne.core.codex import purge_symbol_ids
    from techne.core.stores import plain_connect

    conn = plain_connect(db_path)
    try:
        doomed = [
            row[0]
            for row in conn.execute("SELECT id, file FROM symbols")
            if _is_excluded_stored_path(row[1], repo_root)
        ]
        if not doomed:
            return 0
        purge_symbol_ids(conn, doomed)
        conn.commit()
        log.info("codex_swept_excluded root=%s symbols=%d", repo_root, len(doomed))
        return len(doomed)
    finally:
        conn.close()


def _is_gone(path: Path) -> bool:
    """True only if nothing is at `path`. A file we can't read, or a broken symlink, is
    still there; `lstat`, because `stat` reports a broken link as absent (#872)."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def purge_gone_files(db_path: Path, repo_root: Path) -> list[str]:
    """Delete the rows of files under `repo_root` that no longer exist; returns them.

    The walk visits only files that exist, so a deleted or renamed file's symbols
    stayed, and a blast radius counted its calls as dependents (issue #1254). An
    absolute stored path outside the repo is left alone, as in the skip-list sweep. A
    missing root deletes nothing: that is an unmounted disk or a moved checkout, not a
    repo whose files were all deleted."""
    from techne.core.codex import purge_symbol_ids
    from techne.core.stores import plain_connect

    if not repo_root.is_dir():
        return []
    conn = plain_connect(db_path)
    try:
        gone = []
        for (file_str,) in conn.execute("SELECT DISTINCT file FROM symbols").fetchall():
            path = repo_root / file_str  # an absolute file_str replaces the root
            if path.is_relative_to(repo_root) and _is_gone(path):
                gone.append(file_str)
        if not gone:
            return []
        doomed = [
            row[0]
            for file_str in gone
            for row in conn.execute("SELECT id FROM symbols WHERE file = ?", (file_str,))
        ]
        purge_symbol_ids(conn, doomed)
        conn.commit()
        log.info("codex_purged_gone root=%s files=%d symbols=%d", repo_root, len(gone), len(doomed))
        return gone
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Public single-file surface — for external callers (e.g. the reindex-on-edit
# freshness path, techne#301) that need one file indexed without a RepoSource.
# Depend on these, NOT the leading-underscore internals.
# ---------------------------------------------------------------------------


def _index_file_safe(
    db_path: Path, file_path: Path, repo_root: Path, *, force: bool = False
) -> tuple[int, bool]:
    """(symbol_count, failed). Best-effort per file — one bad file must never abort
    a whole-repo walk — but the failure is COUNTABLE instead of an anonymous 0."""
    try:
        return _index_file(db_path, file_path, repo_root, force=force), False
    except IndexFailure:
        return 0, True


def index_file(db_path: Path, file_path: Path, repo_root: Path) -> int:
    """Index a single file into a repo's codex db; returns the symbol count
    (incremental — an unchanged file is a no-op via its stored hash).

    Stays best-effort and int-returning for its existing callers (the
    reindex-on-edit rail, techne#301): a failure returns 0, and its cause is already
    logged, by _index_file or, for a missing grammar, by the grammar cache. Callers that must distinguish "unchanged" from "failed" should
    use _index_file_safe or catch IndexFailure directly."""
    count, _failed = _index_file_safe(db_path, file_path, repo_root)
    return count


def is_indexable_path(file_path: Path) -> bool:
    """True if this file's extension maps to a codex-indexable language."""
    return file_path.suffix.lower() in _EXT_LANGUAGE


# ---------------------------------------------------------------------------
# RepoSource — the SourceAdapter
# ---------------------------------------------------------------------------


class RepoSource:
    """SourceAdapter that indexes a repository's Python, TypeScript and Go symbols.

    Satisfies the SourceAdapter Protocol (techne.sync.adapter.SourceAdapter).
    Drives codex.db via the tree-sitter extraction layer; no core techne.db
    tables are touched — codex is a fully separate domain store.

    Usage (from the CLI / tests):
        src = RepoSource(codex_db_path, Path("/path/to/repo"))
        src.initial_walk()   # one-shot full index
        src.start_watch()    # continuous file-change mode
        src.stop_watch()
    """

    def __init__(
        self,
        db_path: Path,
        repo_root: Path,
        *,
        languages: list[str] | None = None,
        debounce_ms: int = 300,
    ) -> None:
        self._db_path = db_path
        self._root = repo_root
        self._languages: set[str] = set(languages or DEFAULT_LANGUAGES)
        self._debounce_ms = debounce_ms
        self._observer = None
        self._debouncer = None
        self._lock = threading.Lock()
        #: Rows removed by the last `initial_walk`'s skip-list sweep (#613). Read
        #: by the CLI so a heal is REPORTED rather than inferred from a shrinking
        #: total — a purge nobody is told about is how #604 stayed invisible.
        self.last_swept = 0
        #: Files whose rows the last initial_walk deleted because they no longer exist.
        self.last_gone: list[str] = []
        #: Files the last initial_walk could not index. Non-zero means the graph is
        #: stale for those paths and the run must not be read as a success (#610).
        self.last_failed = 0
        #: Schema version whose reparse debt forced the last initial_walk, or None.
        self.last_forced_by: str | None = None

    #: codex_meta key naming the schema version that owes a reparse (techne#864).
    #: A KEY RATHER THAN A BOOLEAN so the reason survives into the log and the
    #: CLI line: "forced by v4" is actionable where "forced" is a mystery, and a
    #: future v5 that adds another parse-derived column overwrites it with its
    #: own number rather than colliding with a stale flag.
    REPARSE_OWED_KEY = "reparse_owed_since"

    def _reparse_owed(self) -> str | None:
        """The schema version owing a reparse, or None. Never raises: a db too old
        to have codex_meta simply owes nothing, which is correct — the column that
        created the debt does not exist there either."""
        try:
            from techne.core.codex import get_meta

            return get_meta(self._db_path, self.REPARSE_OWED_KEY)
        except Exception:  # noqa: BLE001
            log.debug("codex: could not read %s", self.REPARSE_OWED_KEY, exc_info=True)
            return None

    def _files_still_owed(self, reparsed: set[str]) -> set[str]:
        """Stored files that still hold pre-reparse rows after this walk.

        A file only picks up a migration's new parse-derived column by being
        RE-PARSED. So the debt is discharged only when every file the index still
        holds rows for was re-parsed in this run — not merely when nothing threw.

        TWO EXCLUSIONS, both deliberate, because the strict form never clears:

        - A file GONE FROM DISK keeps stale rows (nothing deletes them; the
          skip-list sweep only touches excluded paths), and it can never be
          re-parsed. Requiring it would pin the debt open forever on any repo
          that has ever deleted a source file.
        - A file whose extension the indexer does not handle at all cannot carry
          the column either.

        Language SELECTION is deliberately NOT an exclusion: a Python file
        skipped because the run passed `--language typescript` still holds
        pre-migration rows, so it still owes, and the debt must survive that run.
        That is the case that made the weaker predicate wrong.
        """
        from techne.core.stores import plain_connect

        try:
            conn = plain_connect(self._db_path)
            try:
                stored = {r[0] for r in conn.execute("SELECT DISTINCT file FROM symbols")}
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — cannot read: assume nothing owed rather
            # than pinning the debt open on an unreadable store.
            log.debug("codex: could not enumerate stored files", exc_info=True)
            return set()

        # NORMALISE BEFORE DIFFERENCING (Prudence, #872 r3). `reparsed` holds
        # repo-relative strings; a stored row may be absolute — `_is_excluded_stored_path`
        # relativises for exactly that reason — and an absolute row can never
        # equal its relative twin, so it stays in the difference on every run and
        # pins the debt open. That is expensive rather than merely untidy: a
        # pinned debt forces `force=True` on every walk, and `index-all` runs at
        # SessionStart, so it would re-parse every repo at every session start
        # forever. Case is folded on a case-insensitive filesystem for the same
        # reason: `Pkg/A.py` and `pkg/a.py` are one file there and two strings here.
        fold = _paths_are_case_insensitive(self._root)

        def _key(value: str) -> str:
            path = Path(value)
            if path.is_absolute():
                try:
                    value = str(path.relative_to(self._root))
                except ValueError:
                    value = str(path)  # outside the repo; handled below
            return value.casefold() if fold else value

        # `reparsed` is built by `initial_walk` two frames up and is ALWAYS
        # repo-relative, so it needs no normalising — running `_key` over it
        # too would add a branch no test can reach, which is the shape this
        # PR has already had to delete once.
        done = set(reparsed)

        owed: set[str] = set()
        for file_str in stored:
            if _key(file_str) in done:
                continue
            path = Path(file_str)
            if path.is_absolute():
                try:
                    path.relative_to(self._root)
                except ValueError:
                    # OUTSIDE THE REPO ROOT — this walk can never reach it, so it
                    # can never be re-parsed, and demanding it would pin the debt
                    # open exactly as a deleted file would. `_walk_repo` only
                    # descends from the root; a row like this comes from the
                    # absolute-path fallback the arch card names, and belongs to
                    # whatever indexed it, not to this run.
                    continue
            else:
                path = self._root / file_str
            if path.suffix.lower() not in _EXT_LANGUAGE:
                continue  # the indexer never carried this file's column anyway

            # ABSENT IS NOT THE SAME AS UNREADABLE, AND `is_file()` COLLAPSES THEM
            # (Prudence, #872 r3). It returns False for a file that is genuinely
            # gone (ENOENT), for one inside a directory we cannot read (EACCES),
            # and for a broken symlink — and only the FIRST can never be
            # re-parsed. The other two still have rows in this table holding
            # pre-migration values, so excluding them discharged the debt with the
            # data still stale: #864 restored through the exclusion written to
            # prevent it. The broken-symlink route needs no permissions at all —
            # a `git checkout` leaving a dangling link is enough.
            #
            # `lstat`, not `stat`: stat follows the link and reports ENOENT for a
            # broken one, which is the collapse again by another name.
            if not _is_gone(path):
                owed.add(file_str)
        return owed

    def _clear_reparse_owed(self) -> None:
        from techne.core.stores import plain_connect

        try:
            conn = plain_connect(self._db_path)
            try:
                conn.execute("DELETE FROM codex_meta WHERE key = ?", (self.REPARSE_OWED_KEY,))
                conn.commit()
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            log.warning("codex: failed to clear %s", self.REPARSE_OWED_KEY, exc_info=True)

    # ------------------------------------------------------------------
    # SourceAdapter Protocol
    # ------------------------------------------------------------------

    def initial_walk(self, *, force: bool = False) -> int:
        """Walk the repo, index all source files. Returns total symbol count.

        Also persists the repo_root absolute path in codex_meta so query-time
        staleness checks can resolve relative file paths without caller input.

        A REPARSE DEBT RECORDED BY A MIGRATION FORCES THIS RUN (techne#864), and
        clearing it is deferred until the walk has actually succeeded. The debt
        says "a column added by schema version N is parse-derived, so every row
        written before N is NULL for it"; nothing on disk changed, so the
        incremental skip would otherwise make the migration permanently inert —
        measured on the v3->v4 rollout, where four of nine live repos got zero
        `to_module` values and `index-all` reported success on all of them.

        CLEARED ONLY WHEN EVERY STORED FILE WAS ACTUALLY RE-PARSED, which is a
        stronger predicate than "nothing raised" and had to be (Prudence, #872
        r2). `failed` counts only `IndexFailure`, and `_index_file` returns 0
        WITHOUT raising for an unknown extension and for an `OSError` on read (and,
        until techne#1254, for a missing grammar). `_walk_repo` also never visits a
        file whose language is outside `self._languages`. Every one of those
        leaves `failed == 0`, so a weaker predicate discharged the one-shot debt
        while those files kept the very rows the reparse existed to replace.
        Reproduced two ways at the time: with the grammar absent (`symbols 0,
        forced_by 4, failed 0`, debt gone, column still empty), and with
        `codex index --language typescript` on a mixed repo, after which the
        NEXT full-language run reported `forced_by None` — techne#864 again,
        through the mechanism that fixed it.
        """
        owed = self._reparse_owed()
        force = force or owed is not None
        total = 0
        files = 0
        failed = 0
        #: Files this run actually RE-PARSED, as stored-path strings. Only these
        #: can have picked up a column added by the migration; see
        #: `_files_still_owed`.
        reparsed: set[str] = set()
        _GRAMMAR.forget_failures()
        for path in _walk_repo(self._root, self._languages):
            files += 1
            n, did_fail = _index_file_safe(self._db_path, path, self._root, force=force)
            if n:
                try:
                    reparsed.add(str(path.relative_to(self._root)))
                except ValueError:  # pragma: no cover — walk stays under root
                    reparsed.add(str(path))
            total += n
            failed += did_fail
        #: Set when THIS run was forced by a migration debt, so the CLI can say
        #: why an "unchanged" repo just re-parsed in full rather than leaving the
        #: operator to infer it from a surprising duration.
        self.last_forced_by = owed if owed is not None else None
        # A run that failed to index 461 files must SAY SO rather than exit 0
        # (techne#610). Each failure rolls back, so the file silently keeps its
        # previous rows: the graph is stale exactly where the run looked fine.
        self.last_failed = failed

        # Enforce the CURRENT skip list against what is already stored (#613).
        # The walk above cannot do this on its own: it only visits files it is
        # willing to index, so rows written when the skip list was shorter are
        # never revisited. Runs on every full index, which is what makes a
        # skip-list change self-healing rather than needing a migration each time.
        self.last_swept = sweep_excluded_rows(self._db_path, self._root)
        self.last_gone = purge_gone_files(self._db_path, self._root)
        log.info(
            "codex_initial_walk root=%s files=%d symbols=%d swept=%d gone=%d failed=%d",
            self._root,
            files,
            total,
            self.last_swept,
            len(self.last_gone),
            failed,
        )
        if failed:
            log.warning(
                "codex_index_incomplete root=%s failed=%d of %d files — those files kept "
                "their PREVIOUS rows, so the graph is stale where this run looked clean "
                "(tenishai/techne#610)",
                self._root,
                failed,
                files,
            )

        # Persist repo_root so annotate_freshness can resolve relative paths.
        try:
            from techne.core.codex import set_meta

            set_meta(self._db_path, "repo_root", str(self._root.resolve()))
            # RECORDED, NOT INFERRED FROM FILE MTIME (techne#937). The banner needs
            # to say whether this index still describes the checkout, and the db's
            # mtime cannot answer it: mtime moves on any write, including a WAL
            # checkpoint, so it drifts YOUNGER than the actual index and reads
            # fresh when it is not.
            #
            # indexed_head is the STRONGER of the two signals and the reason the
            # banner check needs no git subprocess and no filesystem walk: comparing
            # it to the current HEAD is one small file read plus a string compare.
            # "Indexed before HEAD" is also the honest predicate, where a fixed age
            # threshold is not -- a repo nobody touched for a month is not stale.
            # indexed_at is kept for the age line, which is what an operator reads.
            from datetime import datetime, timezone

            set_meta(
                self._db_path,
                "indexed_at",
                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
            )
            from techne.core.repo import head_sha

            head = head_sha(self._root)
            if head:
                set_meta(self._db_path, "indexed_head", head)
        except Exception:  # noqa: BLE001
            log.warning("codex: failed to persist repo_root in codex_meta", exc_info=True)

        # Discharge the migration debt, but only for a run that got through the
        # whole walk. `failed` counts files that rolled back and KEPT their old
        # rows — exactly the rows the reparse exists to replace — so clearing the
        # debt here would strand them NULL with no record that they are owed.
        if owed is not None:
            still_owed = self._files_still_owed(reparsed)
            if not failed and not still_owed:
                self._clear_reparse_owed()
            else:
                log.warning(
                    "codex: reparse debt (schema v%s) KEPT for %s — %d file(s) failed and "
                    "%d stored file(s) were never re-parsed this run, so their "
                    "parse-derived columns are still unpopulated (tenishai/techne#864). "
                    "First few: %s",
                    owed,
                    self._root,
                    failed,
                    len(still_owed),
                    sorted(still_owed)[:5],
                )

        # No-silent-failures guard: a non-empty repo that produces an empty graph
        # means grammars are missing or the layout is unsupported. total==0 alone
        # is normal on a fully-unchanged re-index, so check the store itself.
        if files and total == 0:
            from techne.core.stores import plain_connect

            conn = plain_connect(self._db_path)
            try:
                count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            finally:
                conn.close()
            if count == 0:
                log.warning(
                    "codex: walked %d source file(s) under %s but produced an empty "
                    "graph — tree-sitter grammars missing "
                    f"(`pip install '{install_spec('codex')}'`) "
                    "or an unsupported repo layout?",
                    files,
                    self._root,
                )
        return total

    def start_watch(self) -> None:
        """Start a watchdog observer for continuous re-indexing. Non-blocking."""
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError as exc:
            raise RuntimeError(
                f"watchdog is not installed; run `pip install '{install_spec('codex')}'`"
            ) from exc

        from techne.watch import Debouncer

        valid_exts = {ext for ext, lang in _EXT_LANGUAGE.items() if lang in self._languages}
        db_path = self._db_path
        root = self._root

        def _on_change(path: Path) -> None:
            if path == root:  # something was deleted or moved away; see _Handler
                with self._lock:
                    for file_str in purge_gone_files(db_path, root):
                        log.info("codex_watch_gone file=%s", file_str)
                return
            if path.suffix.lower() not in valid_exts:
                return
            if _is_excluded_stored_path(str(path), root):
                return
            with self._lock:
                _GRAMMAR.forget_failures()
                n, did_fail = _index_file_safe(db_path, path, root)
                if did_fail:
                    log.warning(
                        "codex_watch_reindex_failed file=%s — kept its previous rows (#610)",
                        path,
                    )
                elif n:
                    log.info("codex_watch_reindex file=%s symbols=%d", path, n)

        self._debouncer = Debouncer(_on_change, self._debounce_ms)
        debouncer = self._debouncer

        class _Handler(FileSystemEventHandler):
            def on_created(self, event) -> None:
                if not event.is_directory:
                    debouncer.schedule(Path(event.src_path))

            def on_modified(self, event) -> None:
                if not event.is_directory:
                    debouncer.schedule(Path(event.src_path))

            # Scheduled on the root, so deleting a directory of files is one purge. It
            # also covers a directory event, whose files may get no event of their own.
            def on_deleted(self, event) -> None:
                debouncer.schedule(root)

            def on_moved(self, event) -> None:
                debouncer.schedule(root)
                # An editor that saves by renaming a temporary file lands here too.
                if not event.is_directory:
                    debouncer.schedule(Path(event.dest_path))

        observer = Observer()
        observer.schedule(_Handler(), str(self._root), recursive=True)
        self._observer = observer
        observer.start()
        log.info("codex_watch_started root=%s", self._root)

    def stop_watch(self) -> None:
        """Stop the watchdog observer and flush pending debounced events."""
        if self._debouncer:
            self._debouncer.flush()
        if self._observer:
            self._observer.stop()
            self._observer.join()
            self._observer = None
        log.info("codex_watch_stopped")

    def health(self) -> bool:
        """True if the repo root exists."""
        return self._root.exists()
