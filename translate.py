#!/usr/bin/env python3
"""
mcporter translate: the standalone Java <-> Lua translator.

    python3 translate.py java2lua <file.class | file.jar | dir> ... [-o OUT]
    python3 translate.py lua2java <file.lua | dir> ... [-o OUT] [--compile] [--run]

`java2lua` reads JVM bytecode (a single class, a jar/zip, or a folder of
classes) and writes readable Lua modules that preserve the Java semantics:
structured `if`/`while`/`switch` where it can prove the shape, a correct state
machine where it cannot, plus the shared `jvm.lua` runtime with 0-based
bounds-checked arrays, Java integer division, string/boxing intrinsics,
try/catch via `pcall` and invokedynamic lambdas.

`lua2java` reads Lua source (5.1 - 5.4 syntax) and writes Java 8 sources that
behave like the script: `Object` values, `Cell`-boxed locals so closures share
upvalues, `Object[]` for multiple returns and varargs, metamethods, and a
self-contained `LuaRuntime` with the standard library.  Add `--compile` to run
`javac` on the result, and `--run` to execute it.

Nothing here needs a JDK or a Lua interpreter to *convert*; they are only used
by `--compile` / `--run` and by `--check`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile

from mcporter import __version__, luacheck
from mcporter import l2j
from mcporter.j2l import J2LStats, translate_classes

_SKIP_CLASS_SUFFIXES = ("module-info.class", "package-info.class")


# ---------------------------------------------------------------------------
# Input expansion
# ---------------------------------------------------------------------------
def _iter_class_files(path: str, max_classes: int) -> list[tuple[str, bytes]]:
    """Read every .class file from a file, jar/zip or directory."""
    out: list[tuple[str, bytes]] = []
    if os.path.isfile(path):
        low = path.lower()
        if low.endswith(".class"):
            with open(path, "rb") as fh:
                return [(path, fh.read())]
        if low.endswith((".jar", ".zip", ".litemod")):
            try:
                with zipfile.ZipFile(path) as zf:
                    for name in sorted(zf.namelist()):
                        if not name.endswith(".class"):
                            continue
                        if name.startswith("META-INF/versions/"):
                            continue
                        if name.endswith(_SKIP_CLASS_SUFFIXES):
                            continue
                        out.append((f"{path}!{name}", zf.read(name)))
                        if len(out) >= max_classes:
                            break
            except (OSError, zipfile.BadZipFile) as exc:
                raise ValueError(f"cannot read archive {path}: {exc}") from exc
            return out
        raise ValueError(f"not a .class or .jar/.zip file: {path}")
    if os.path.isdir(path):
        for base, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in ("META-INF", ".git")]
            for name in sorted(files):
                if not name.endswith(".class"):
                    continue
                if name.endswith(_SKIP_CLASS_SUFFIXES):
                    continue
                full = os.path.join(base, name)
                with open(full, "rb") as fh:
                    out.append((full, fh.read()))
                if len(out) >= max_classes:
                    return out
        return out
    raise FileNotFoundError(path)


def _iter_lua_files(path: str) -> list[str]:
    if os.path.isfile(path):
        if not path.lower().endswith(".lua"):
            raise ValueError(f"not a .lua file: {path}")
        return [path]
    if os.path.isdir(path):
        found: list[str] = []
        for base, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for name in sorted(files):
                if name.endswith(".lua"):
                    found.append(os.path.join(base, name))
        return found
    raise FileNotFoundError(path)


def _default_out(inputs: list[str], suffix: str) -> str:
    if len(inputs) == 1:
        base = os.path.basename(os.path.normpath(inputs[0]))
        stem = os.path.splitext(base)[0] or base
        return os.path.join(os.getcwd(), f"{stem}_{suffix}")
    return os.path.join(os.getcwd(), f"translated_{suffix}")


def _inner_siblings(path: str) -> list[tuple[str, bytes]]:
    """Sibling `Outer$Inner.class` files for a single class input.

    Compiling one file is a common way to try the translator; nested and
    anonymous classes live in separate `.class` files next to it, and a
    module that cannot find them would fail when a method is called.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    folder = os.path.dirname(os.path.abspath(path))
    found: list[tuple[str, bytes]] = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return found
    for name in names:
        if name.startswith(stem + "$") and name.endswith(".class"):
            full = os.path.join(folder, name)
            with open(full, "rb") as fh:
                found.append((full, fh.read()))
    return found


def _rel_lua_name(rel: str) -> str:
    """`logic/Foo.lua` -> `Foo.lua` for the standalone output folder."""
    if rel.startswith("logic/"):
        return rel.split("/", 1)[1]
    return rel


def _write_lua_tree(files: dict[str, str], outdir: str) -> list[str]:
    os.makedirs(outdir, exist_ok=True)
    written: list[str] = []
    for rel, src in sorted(files.items()):
        name = _rel_lua_name(rel)
        path = os.path.join(outdir, name)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(src)
        written.append(name)
    loader = [
        "-- mcporter: loads every translated Java class.",
        "-- Works as a Luanti mod init.lua, or standalone with dofile().",
        'local _dir = (core and core.get_modpath and core.get_current_modname() and'
        ' core.get_modpath(core.get_current_modname())) or "."',
        "local function _load(name) pcall(dofile, _dir .. \"/\" .. name) end",
    ]
    # The runtime first: each class inlines what it needs, but loading it up
    # front keeps the shared table complete for code that calls into it.
    ordered = (["jvm.lua"] if "jvm.lua" in written else []) + [
        n for n in written if n != "jvm.lua"]
    for name in ordered:
        loader.append(f"_load({json.dumps(name)})")
    with open(os.path.join(outdir, "init.lua"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(loader) + "\n")
    return written


# ---------------------------------------------------------------------------
# java2lua
# ---------------------------------------------------------------------------
def run_java2lua(args) -> int:
    classes: list[tuple[str, bytes]] = []
    for path in args.input:
        if not os.path.exists(path):
            print(f"error: input not found: {path}", file=sys.stderr)
            return 2
        try:
            found = _iter_class_files(path, args.max_classes)
            if os.path.isfile(path) and path.lower().endswith(".class"):
                seen = {p for p, _b in found}
                found += [item for item in _inner_siblings(path)
                          if item[0] not in seen]
            classes.extend(found)
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if not classes:
        print("error: no .class files found in the input", file=sys.stderr)
        return 2

    stats = J2LStats()
    files = translate_classes(classes, stats)
    lua_files = {k: v for k, v in files.items() if k.endswith(".lua")}
    if not lua_files:
        print("error: none of the class files could be translated", file=sys.stderr)
        return 1

    outdir = args.out or _default_out(args.input, "lua")
    try:
        written = _write_lua_tree(lua_files, outdir)
    except OSError as exc:
        print(f"error: cannot write to {outdir}: {exc}", file=sys.stderr)
        return 2

    issues = {}
    if args.check:
        for name in written:
            found = luacheck.check_file(os.path.join(outdir, name))
            if found:
                issues[name] = [f"line {i.line}: {i.message}" for i in found]

    if not args.quiet:
        print(f"java2lua: {stats.classes} class(es), "
              f"{stats.translated_methods}/{stats.methods} method(s), "
              f"{stats.instructions} instruction(s) -> {outdir}")
        print(f"          {len(written)} Lua file(s)" +
              (" incl. the jvm runtime" if "jvm.lua" in written else ""))
        if stats.unsupported:
            top = ", ".join(f"{k} x{v}" for k, v in
                            sorted(stats.unsupported.items(), key=lambda kv: -kv[1])[:8])
            print(f"          untranslated opcodes: {top}")
        if issues:
            for name, found in issues.items():
                for line in found:
                    print(f"error: {name}:{line}", file=sys.stderr)
        elif args.check:
            print("          Lua syntax check passed")
    strict_failed = bool(args.strict and stats.unsupported)
    if strict_failed:
        print("error: untranslated opcodes were left in the output (--strict)",
              file=sys.stderr)

    if args.json:
        print(json.dumps({
            "direction": "java2lua",
            "outdir": outdir,
            "classes": stats.classes,
            "methods": stats.methods,
            "translated_methods": stats.translated_methods,
            "instructions": stats.instructions,
            "unsupported_opcodes": dict(sorted(stats.unsupported.items(),
                                               key=lambda kv: -kv[1])),
            "files": written,
            "lua_check": issues,
        }, indent=2))
    return 1 if (issues or strict_failed) else 0


# ---------------------------------------------------------------------------
# lua2java
# ---------------------------------------------------------------------------
def run_lua2java(args) -> int:
    lua_paths: list[str] = []
    for path in args.input:
        if not os.path.exists(path):
            print(f"error: input not found: {path}", file=sys.stderr)
            return 2
        try:
            lua_paths.extend(_iter_lua_files(path))
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if not lua_paths:
        print("error: no .lua files found in the input", file=sys.stderr)
        return 2

    outdir = args.out or _default_out(args.input, "java")
    os.makedirs(outdir, exist_ok=True)
    translations = []
    try:
        if len(lua_paths) == 1:
            translations.append(l2j.translate_lua_file(
                lua_paths[0], outdir, args.class_name, args.package))
        else:
            translations.extend(l2j.translate_lua_files(
                lua_paths, outdir, args.package))
    except Exception as exc:  # noqa: BLE001 - report the offending file
        if os.environ.get("MCPORTER_DEBUG"):
            raise
        print(f"error: {exc}", file=sys.stderr)
        return 1

    names = sorted({n for t in translations for n in t.files})
    warnings = [(t.class_name, w) for t in translations for w in t.warnings]

    if not args.quiet:
        print(f"lua2java: {len(translations)} file(s) -> {outdir}")
        print(f"          {len(names)} Java source file(s) "
              f"(runtime included)")
    for cls, text in warnings:
        print(f"warning: {cls}: {text}", file=sys.stderr)

    exit_code = 0
    if args.strict and warnings:
        print("error: lossy conversions were reported (--strict)", file=sys.stderr)
        exit_code = 1
    if args.compile or args.run:
        ok, messages, dest = l2j.compile_java(outdir)
        if not args.quiet:
            print("          javac: " + ("ok" if ok else f"{len(messages)} message(s)"))
        if not ok:
            for line in messages:
                print(f"error: {line}", file=sys.stderr)
            exit_code = 1
        elif args.run:
            for t in translations:
                qualified = f"{args.package}.{t.main_class}" if args.package else t.main_class
                code, output = l2j.run_java(dest, qualified)
                if not args.quiet:
                    print(f"--- {qualified} (exit {code})")
                if output:
                    sys.stdout.write(output)
                    if not output.endswith("\n"):
                        sys.stdout.write("\n")
                if code != 0:
                    exit_code = 1

    if args.json:
        print(json.dumps({
            "direction": "lua2java",
            "outdir": outdir,
            "classes": [t.class_name for t in translations],
            "files": names,
            "warnings": [f"{c}: {w}" for c, w in warnings],
        }, indent=2))
    return exit_code


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="mcporter translate",
        description="Translate Java bytecode to Lua, and Lua source to Java.",
    )
    ap.add_argument("--version", action="version", version=f"mcporter {__version__}")
    sub = ap.add_subparsers(dest="command")

    j2l_parser = sub.add_parser(
        "java2lua", aliases=["j2l"],
        help="translate .class / .jar / class folders into Lua modules")
    j2l_parser.add_argument("input", nargs="+", help=".class, .jar/.zip, or a folder of classes")
    j2l_parser.add_argument("-o", "--out", default=None,
                            help="output folder (default: <name>_lua next to the input)")
    j2l_parser.add_argument("--check", action="store_true",
                            help="run the built-in Lua syntax check on the output")
    j2l_parser.add_argument("--strict", action="store_true",
                            help="exit non-zero when opcodes were not translated")
    j2l_parser.add_argument("--max-classes", type=int, default=6000,
                            help="stop after this many class files (default: 6000)")
    j2l_parser.add_argument("--json", action="store_true", help="print a JSON summary")
    j2l_parser.add_argument("--quiet", action="store_true", help="only print errors")
    j2l_parser.set_defaults(func=run_java2lua)

    l2j_parser = sub.add_parser(
        "lua2java", aliases=["l2j"],
        help="translate Lua source files into Java 8 sources")
    l2j_parser.add_argument("input", nargs="+", help=".lua file or a folder of Lua files")
    l2j_parser.add_argument("-o", "--out", default=None,
                            help="output folder (default: <name>_java next to the input)")
    l2j_parser.add_argument("--class-name", default=None,
                            help="Java class name for a single input file")
    l2j_parser.add_argument("--package", default="",
                            help="Java package for the generated classes and runtime")
    l2j_parser.add_argument("--compile", action="store_true",
                            help="compile the generated Java with javac")
    l2j_parser.add_argument("--run", action="store_true",
                            help="compile and run the generated program (implies --compile)")
    l2j_parser.add_argument("--strict", action="store_true",
                            help="exit non-zero when a lossy conversion is reported")
    l2j_parser.add_argument("--json", action="store_true", help="print a JSON summary")
    l2j_parser.add_argument("--quiet", action="store_true", help="only print errors")
    l2j_parser.set_defaults(func=run_lua2java)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "command", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
