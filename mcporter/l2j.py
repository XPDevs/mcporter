"""
Lua -> Java source translator.

This turns a parsed Lua chunk into a self-contained Java 8 program that
behaves like the original script: same values, same multiple returns, same
closures, same standard library calls.  It is not a "pretty print a subset"
toy; the generated code is a direct, faithful lowering:

    Local(x)              final Cell x = Cell.of(value);
    x = v                 x.v = v;
    t[k] = v              LuaRuntime.setIndex(t, k, v);
    a and b               LuaRuntime.and(a, () -> b)   (short circuit kept)
    function(a, ...)      private static Object[] fnN(Cell[] up, Object[] args)
    for i = 1, n          numeric loop over a Cell, never a Java primitive
    return a, f()         return LuaRuntime.ret(a, f());
    #t / t..s / ==         LuaRuntime.len / concat / eq

Values are Object: null=nil, Boolean, Double, String, LuaTable, LuaFunction.
Every Lua local is a Cell so a closure and its parent share the variable,
exactly like an upvalue.  See `mcporter/java_runtime.py` for the runtime.

Control flow: `break` and the usual `goto continue ... ::continue::` loop
idiom map to Java `break` / `continue`.  Any other `goto` is lowered to a
state machine: the enclosing block becomes

    int __pc = 0;
    dispatch: while (true) {
      switch (__pc) {
        case 0: { <code before the first label> __pc = 1; continue dispatch; }
        case 1: { <code up to the next label> ... }
        default: { break dispatch; }
      }
    }

Locals that the labels can see are declared as cells before the dispatcher
(Lua forbids jumping into the scope of a local, so a cell that is still null
is never readable at the target), and `break` inside the machine is labelled
with the enclosing Lua loop so it leaves the loop, not the `switch`.

The emitter is deliberately conservative: when a construct cannot be
lowered faithfully (a label inside a `repeat` body, a `<close>` variable) it
still produces compilable Java and records a warning in
`LuaTranslation.warnings` instead of silently changing behaviour.

Known model limits, shared with the runtime: numbers are doubles (Lua 5.1
style, no integer sub-type) and strings are Java Strings, so byte-oriented
string functions count UTF-16 units rather than UTF-8 bytes for non-ASCII
text.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Iterable, Optional

from . import lua_ast as A
from .java_runtime import runtime_files

JAVA_KEYWORDS = {
    "abstract", "assert", "boolean", "break", "byte", "case", "catch", "char",
    "class", "const", "continue", "default", "do", "double", "else", "enum",
    "extends", "final", "finally", "float", "for", "goto", "if", "implements",
    "import", "instanceof", "int", "interface", "long", "native", "new",
    "package", "private", "protected", "public", "return", "short", "static",
    "strictfp", "super", "switch", "synchronized", "this", "throw", "throws",
    "transient", "try", "void", "volatile", "while", "true", "false", "null",
    "var", "record", "yield",
}

# Standard libraries whose members are called directly through LuaRuntime.std.
STD_LIBS = {"string", "table", "math", "os", "io", "coroutine", "utf8", "debug"}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
@dataclass
class LuaTranslation:
    """Result of translating one Lua chunk."""
    files: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    class_name: str = "LuaChunk"
    main_class: str = "LuaChunk"


def lua_to_java(chunk_or_source, class_name: str = "LuaChunk",
                package: str = "") -> LuaTranslation:
    """Translate a Lua chunk (AST or source string) to Java source files."""
    chunk = _as_chunk(chunk_or_source)
    class_name = java_class_name(class_name)
    emitter = _JavaEmitter(chunk, class_name, package)
    return emitter.run()


def translate_lua_file(path: str, outdir: str, class_name: str | None = None,
                       package: str = "") -> LuaTranslation:
    """Translate one .lua file and write the Java sources into `outdir`."""
    from .luaparse import parse
    with open(path, "r", encoding="utf-8") as fh:
        source = fh.read()
    if class_name is None:
        class_name = java_class_name(os.path.splitext(os.path.basename(path))[0])
    chunk = parse(source, source_name=path)
    chunk.source = path
    translation = lua_to_java(chunk, class_name, package)
    _write_files(translation.files, outdir)
    return translation


def translate_lua_files(paths: Iterable[str], outdir: str, package: str = "",
                        class_names: Optional[dict[str, str]] = None
                        ) -> list[LuaTranslation]:
    """Translate several .lua files into one Java package directory."""
    from .luaparse import parse
    results: list[LuaTranslation] = []
    used: set[str] = set()
    runtime_written = False
    for path in paths:
        with open(path, "r", encoding="utf-8") as fh:
            source = fh.read()
        wanted = (class_names or {}).get(path)
        base = wanted or java_class_name(os.path.splitext(os.path.basename(path))[0])
        name = base
        i = 2
        while name in used:
            name = f"{base}_{i}"
            i += 1
        used.add(name)
        chunk = parse(source, source_name=path)
        chunk.source = path
        translation = lua_to_java(chunk, name, package)
        if runtime_written:
            translation.files = {k: v for k, v in translation.files.items()
                                 if not k.endswith(("LuaRuntime.java", "LuaTable.java",
                                                    "LuaFunction.java", "Cell.java",
                                                    "LuaError.java", "LuaCoroutine.java"))}
        _write_files(translation.files, outdir)
        runtime_written = True
        results.append(translation)
    return results


def compile_java(outdir: str, dest: str | None = None, javac: str | None = None
                 ) -> tuple[bool, list[str], str | None]:
    """Compile every .java file in `outdir` into `dest`.

    Returns (ok, compiler messages, class output directory).  The output
    directory is None when no compiler is available or compilation cannot
    start; callers can show the messages as-is.
    """
    javac = javac or _find_tool("javac")
    if not javac:
        return False, ["javac not found; install a JDK to compile the generated Java"], None
    if dest is None:
        dest = tempfile.mkdtemp(prefix="mcporter_classes_")
    os.makedirs(dest, exist_ok=True)
    files = []
    for base, _dirs, names in os.walk(outdir):
        for n in names:
            if n.endswith(".java"):
                files.append(os.path.join(base, n))
    if not files:
        return False, ["no Java sources found in " + outdir], None
    try:
        cmd = [javac, "-encoding", "UTF-8", "-d", dest]
        release = _javac_release(javac)
        if release:
            cmd += ["--release", release]
        cmd += sorted(files)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode == 0:
            return True, [], dest
        out = (proc.stdout or "") + (proc.stderr or "")
        return False, [line for line in out.splitlines() if line.strip()], dest
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [f"javac failed to run: {exc}"], dest


def run_java(class_dir: str, main_class: str, args: Optional[list[str]] = None,
             java: str | None = None, timeout: int = 120) -> tuple[int, str]:
    """Run a compiled class; returns (exit code, combined output)."""
    java = java or _find_tool("java")
    if not java:
        return 127, "java not found; install a JDK to run the generated Java"
    cmd = [java, "-cp", class_dir, main_class] + list(args or [])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"java failed to run: {exc}"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def check_java(outdir: str, javac: str | None = None) -> list[str]:
    """Compile every .java file in `outdir`; return compiler messages."""
    javac = javac or _find_tool("javac")
    if not javac:
        return ["javac not found; cannot verify the generated Java"]
    files = []
    for base, _dirs, names in os.walk(outdir):
        for n in names:
            if n.endswith(".java"):
                files.append(os.path.join(base, n))
    if not files:
        return ["no Java sources found in " + outdir]
    tmp = tempfile.mkdtemp(prefix="mcporter_javac_")
    try:
        cmd = [javac, "-encoding", "UTF-8", "-d", tmp]
        release = _javac_release(javac)
        if release:
            cmd += ["--release", release]
        cmd += files
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode == 0:
            return []
        out = (proc.stdout or "") + (proc.stderr or "")
        return [line for line in out.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"javac failed to run: {exc}"]
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Naming helpers
# ---------------------------------------------------------------------------
def java_class_name(text: str) -> str:
    """Turn a file stem into a valid Java class name."""
    parts = re.split(r"[^0-9A-Za-z]+", text or "")
    name = "".join(p[:1].upper() + p[1:] for p in parts if p)
    if not name:
        name = "LuaChunk"
    if name[0].isdigit():
        name = "Lua" + name
    if name in JAVA_KEYWORDS:
        name += "Chunk"
    return name


def java_ident(name: str) -> str:
    """A valid Java identifier for a Lua name."""
    out = []
    for i, ch in enumerate(name):
        if ch.isalnum() or ch == "_":
            out.append(ch if not (i == 0 and ch.isdigit()) else "_" + ch)
        else:
            out.append("_")
    ident = "".join(out) or "_"
    if ident == "_":
        ident = "_lua"
    if ident[0].isdigit():
        ident = "_" + ident
    if ident in JAVA_KEYWORDS:
        ident = "_" + ident
    return ident


def java_string(value: str) -> str:
    """A Java string literal that survives every code point."""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif code < 32 or code == 127:
            out.append("\\u%04x" % code)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def java_number(value: float) -> str:
    if value != value:                       # NaN
        return "Double.valueOf(Double.NaN)"
    if value == float("inf"):
        return "Double.valueOf(Double.POSITIVE_INFINITY)"
    if value == float("-inf"):
        return "Double.valueOf(Double.NEGATIVE_INFINITY)"
    return f"Double.valueOf({value!r})"


def _find_tool(name: str) -> str | None:
    from shutil import which
    found = which(name)
    if found:
        return found
    # A JDK unpacked under /tmp/tools (test environment), JAVA_HOME, or /usr/lib/jvm.
    roots = ["/tmp/tools", "/usr/lib/jvm"]
    if os.environ.get("JAVA_HOME"):
        roots.insert(0, os.environ["JAVA_HOME"])
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root), reverse=True)
        except OSError:
            continue
        for entry in entries:
            candidate = os.path.join(root, entry, "bin", name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _javac_release(javac: str) -> str | None:
    """Use --release 8 when the compiler supports it (keeps output Java 8)."""
    try:
        proc = subprocess.run([javac, "-version"], capture_output=True, text=True,
                              timeout=30)
        text = (proc.stdout or "") + (proc.stderr or "")
        m = re.search(r"javac (\d+)", text)
        if m and int(m.group(1)) >= 9:
            return "8"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _write_files(files: dict[str, str], outdir: str) -> None:
    os.makedirs(outdir, exist_ok=True)
    for name, content in files.items():
        path = os.path.join(outdir, name)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)


def _as_chunk(value) -> A.Chunk:
    if isinstance(value, A.Chunk):
        return value
    if isinstance(value, str):
        from .luaparse import parse
        return parse(value, source_name="(string)")
    raise TypeError("expected a Chunk or Lua source string, got "
                    + type(value).__name__)


# ---------------------------------------------------------------------------
# Free-variable analysis (for closure capture)
# ---------------------------------------------------------------------------
class _FreeNames:
    """Lexically-scoped free-variable collection for one function."""

    def __init__(self, params: Iterable[str]):
        self.frames: list[set[str]] = [set(params)]
        self.free: list[str] = []
        self._seen: set[str] = set()

    def push(self) -> None:
        self.frames.append(set())

    def pop(self) -> None:
        self.frames.pop()

    def declare(self, name: str) -> None:
        self.frames[-1].add(name)

    def use(self, name: str) -> None:
        if self._bound(name):
            return
        if name not in self._seen:
            self._seen.add(name)
            self.free.append(name)

    def _bound(self, name: str) -> bool:
        return any(name in frame for frame in reversed(self.frames))


def free_names(func: A.FunctionExpr) -> list[str]:
    """Names a function body reads that it does not declare itself."""
    names = _FreeNames(func.params)
    if func.name and ":" in func.name:
        names.declare("self")
    _scan_block(func.body, names)
    return names.free


def _scan_block(block: A.Block, names: _FreeNames) -> None:
    names.push()
    for stat in block.statements:
        _scan_stat(stat, names)
    names.pop()


def _scan_expr(expr, names: _FreeNames) -> None:
    if isinstance(expr, A.Name):
        names.use(expr.id)
    elif isinstance(expr, A.FunctionExpr):
        # A nested closure's free names are reads in this scope.
        for name in free_names(expr):
            names.use(name)
    elif isinstance(expr, A.Index):
        _scan_expr(expr.obj, names)
        _scan_expr(expr.key, names)
    elif isinstance(expr, A.Call):
        _scan_expr(expr.func, names)
        for a in expr.args:
            _scan_expr(a, names)
    elif isinstance(expr, A.MethodCall):
        _scan_expr(expr.obj, names)
        for a in expr.args:
            _scan_expr(a, names)
    elif isinstance(expr, A.BinOp):
        _scan_expr(expr.left, names)
        _scan_expr(expr.right, names)
    elif isinstance(expr, A.UnOp):
        _scan_expr(expr.operand, names)
    elif isinstance(expr, A.Paren):
        _scan_expr(expr.inner, names)
    elif isinstance(expr, A.Table):
        for f in expr.fields:
            if f.key is not None:
                _scan_expr(f.key, names)
            if f.value is not None:
                _scan_expr(f.value, names)
    # literals and varargs need nothing


def _scan_stat(stat: A.Stat, names: _FreeNames) -> None:
    if isinstance(stat, A.Local):
        for e in stat.exprs:
            _scan_expr(e, names)
        for name in stat.names:
            names.declare(name)
    elif isinstance(stat, A.LocalFunction):
        names.declare(stat.name)
        for name in free_names(stat.func):
            names.use(name)
    elif isinstance(stat, A.Assign):
        for e in stat.exprs:
            _scan_expr(e, names)
        for t in stat.targets:
            _scan_expr(t, names)
    elif isinstance(stat, A.CallStat):
        _scan_expr(stat.call, names)
    elif isinstance(stat, A.Do):
        _scan_block(stat.body, names)
    elif isinstance(stat, A.While):
        _scan_expr(stat.cond, names)
        _scan_block(stat.body, names)
    elif isinstance(stat, A.Repeat):
        names.push()
        for s in stat.body.statements:
            _scan_stat(s, names)
        _scan_expr(stat.cond, names)
        names.pop()
    elif isinstance(stat, A.If):
        for cond, block in stat.clauses:
            _scan_expr(cond, names)
            _scan_block(block, names)
        if stat.orelse is not None:
            _scan_block(stat.orelse, names)
    elif isinstance(stat, A.NumericFor):
        for e in (stat.start, stat.stop, stat.step):
            if e is not None:
                _scan_expr(e, names)
        names.push()
        names.declare(stat.name)
        for s in stat.body.statements:
            _scan_stat(s, names)
        names.pop()
    elif isinstance(stat, A.GenericFor):
        for e in stat.exprs:
            _scan_expr(e, names)
        names.push()
        for n in stat.names:
            names.declare(n)
        for s in stat.body.statements:
            _scan_stat(s, names)
        names.pop()
    elif isinstance(stat, A.Return):
        for e in stat.exprs:
            _scan_expr(e, names)
    # Break / Goto / Label / Empty declare and read nothing


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------
@dataclass
class _Ref:
    kind: str                  # "cell" | "up" | "global"
    name: str = ""             # java variable name, or upvalue index


@dataclass
class _Dispatcher:
    """One lowered `goto` state machine (one block with labels)."""
    java_label: str                 # Java label of the `while (true)` loop
    pc_var: str                     # `int __pcN`
    cases: dict[str, int]           # Lua label -> case number
    depth: int = 0                  # nesting depth, for label resolution


class _Scope:
    def __init__(self) -> None:
        self.frames: list[dict[str, _Ref]] = [{}]

    def push(self) -> None:
        self.frames.append({})

    def pop(self) -> None:
        self.frames.pop()

    def declare(self, lua: str, ref: _Ref) -> None:
        self.frames[-1][lua] = ref

    def lookup(self, lua: str) -> Optional[_Ref]:
        for frame in reversed(self.frames):
            if lua in frame:
                return frame[lua]
        return None


# ---------------------------------------------------------------------------
# Emitter
# ---------------------------------------------------------------------------
class _JavaEmitter:
    def __init__(self, chunk: A.Chunk, class_name: str, package: str = "") -> None:
        self.chunk = chunk
        self.class_name = class_name
        self.package = package
        self.warnings: list[str] = []
        self.methods: list[str] = ["", ""]  # filled after the chunk is emitted
        self.used_java: set[str] = set()
        self.uid = 0
        self.fn_count = 0
        self.scope = _Scope()
        self.upmap: dict[str, int] = {}
        self.lines: list[str] = []
        self.depth = 1
        self.continue_labels: list[str] = []      # Lua label names of enclosing loops
        self.continue_targets: list[str] = []     # matching Java loop labels
        self.continue_depths: list[int] = []
        self.loops: list[str] = []                # Java labels of enclosing Lua loops
        self.dispatchers: list[_Dispatcher] = []  # lowered goto blocks, outermost first
        self.hoisted: dict[str, _Ref] = {}        # locals pre-declared for a dispatcher
        self.source = chunk.source or "(chunk)"

    # -- output helpers ----------------------------------------------------
    def emit(self, line: str) -> None:
        self.lines.append("    " * self.depth + line)

    def blank(self) -> None:
        self.lines.append("")

    def unique(self, hint: str) -> str:
        self.uid += 1
        return f"_{java_ident(hint)}{self.uid}"

    def new_java(self, lua_name: str) -> str:
        base = java_ident(lua_name)
        name = base
        i = 2
        while name in self.used_java:
            name = f"{base}_{i}"
            i += 1
        self.used_java.add(name)
        return name

    def warn(self, node: A.Node, message: str) -> None:
        line = getattr(node, "line", 0) or 0
        self.warnings.append(f"line {line}: {message}" if line else message)

    # -- entry point -------------------------------------------------------
    def run(self) -> LuaTranslation:
        body = self.chunk.body
        self.used_java.update({"args", "up", "varargs"})
        self.emit("public static Object[] chunk(final Object[] varargs) {")
        self.depth += 1
        self.scope.push()
        self._params([], body, is_chunk=True)
        terminated = self._emit_body(body, method_body=True)
        if not terminated and not _ends_with_return(body):
            self.emit("return new Object[0];")
        self.scope.pop()
        self.depth -= 1
        self.emit("}")
        chunk_method = "\n".join(self.lines)

        methods_src = "\n".join(m for m in self.methods if m)
        parts = [
            "// Translated from Lua by mcporter l2j.",
            f"// Source: {self.source}",
            "// Values: null=nil, Boolean, Double, String, LuaTable, LuaFunction.",
            "// Every Lua local is a Cell so closures share it, as in Lua.",
        ]
        if self.warnings:
            parts.append("// Translation warnings:")
            for w in self.warnings:
                parts.append("//   " + w.replace("*/", "* /"))
        if self.package:
            parts.append("")
            parts.append(f"package {self.package};")
        parts += ["", "@SuppressWarnings({\"unchecked\", \"varargs\"})",
                  f"public final class {self.class_name} {{",
                  "    private " + self.class_name + "() {",
                  "    }",
                  "",
                  "    public static void main(String[] args) {",
                  "        chunk(new Object[0]);",
                  "    }",
                  "",
                  chunk_method]
        if methods_src:
            parts += ["", methods_src]
        parts += ["}", ""]
        sources = {f"{self.class_name}.java": "\n".join(parts)}
        sources.update(runtime_files(self.package))
        return LuaTranslation(files=sources, warnings=list(self.warnings),
                              class_name=self.class_name,
                              main_class=self.class_name)

    def _params(self, params: list[str], body: A.Block, vararg: bool = False,
                is_chunk: bool = False) -> None:
        for i, p in enumerate(params):
            java = self.new_java(p)
            self.emit(f"final Cell {java} = Cell.of(args.length > {i} ? args[{i}] : null);")
            self.scope.declare(p, _Ref("cell", java))
        if vararg:
            self.emit(f"final Object[] varargs = LuaRuntime.varargs(args, {len(params)});")

    # -- statements --------------------------------------------------------
    def stat(self, stat: A.Stat) -> None:
        if isinstance(stat, A.Local):
            self._local(stat)
        elif isinstance(stat, A.LocalFunction):
            self._local_function(stat)
        elif isinstance(stat, A.Assign):
            self._assign(stat)
        elif isinstance(stat, A.CallStat):
            expr = self.expr(stat.call, array=True)
            self.emit(expr + ";")
        elif isinstance(stat, A.Do):
            self.emit("{")
            self.depth += 1
            self.block(stat.body)
            self.depth -= 1
            self.emit("}")
        elif isinstance(stat, A.While):
            self._while(stat)
        elif isinstance(stat, A.Repeat):
            self._repeat(stat)
        elif isinstance(stat, A.If):
            self._if(stat)
        elif isinstance(stat, A.NumericFor):
            self._numeric_for(stat)
        elif isinstance(stat, A.GenericFor):
            self._generic_for(stat)
        elif isinstance(stat, A.Return):
            self._return(stat)
        elif isinstance(stat, A.Break):
            # Inside a lowered goto machine the `break` must leave the Lua
            # loop, not the Java `switch` that dispatches the block.
            if self.dispatchers and self.loops:
                self.emit(f"break {self.loops[-1]};")
            else:
                self.emit("break;")
        elif isinstance(stat, A.Label):
            # Case labels of a lowered block are consumed by _dispatch; a
            # label that reaches here is a loop `continue` target or a label
            # with no goto, so there is nothing to emit.
            return
        elif isinstance(stat, A.Goto):
            target = self._goto_target(stat.label)
            if target is None:
                self.warn(stat, f"goto '{stat.label}' has no Java equivalent and was "
                                "dropped; control flow after it may differ")
                self.emit(f"// TODO(lua->java): goto {java_ident(stat.label)} dropped")
            elif target[0] == "continue":
                # A labelled continue is needed when the goto sits inside a
                # dispatcher loop, where plain `continue` would re-enter it.
                self.emit(f"continue {target[1]};" if self.dispatchers else "continue;")
            else:
                machine: _Dispatcher = target[1]
                self.emit(f"{machine.pc_var} = {machine.cases[stat.label]};")
                self.emit(f"continue {machine.java_label};")
        elif isinstance(stat, A.Empty):
            return
        else:  # pragma: no cover - parser never produces anything else
            self.warn(stat, f"unsupported statement {type(stat).__name__}")

    def block(self, block: A.Block) -> None:
        self._emit_body(block)

    def _emit_body(self, block: A.Block, method_body: bool = False) -> bool:
        """Emit a block in a fresh scope.

        Returns True when the emitted code is guaranteed to return on every
        path (a lowered goto machine for a whole method body), so the caller
        must not add a trailing `return`.
        """
        self.scope.push()
        if self._has_real_label(block):
            terminated = self._dispatch(block, method_body)
        else:
            for s in block.statements:
                self.stat(s)
            terminated = False
        self.scope.pop()
        return terminated

    # -- goto lowering -----------------------------------------------------
    def _has_real_label(self, block: A.Block) -> bool:
        """True when the block has a label that is not a loop continue target."""
        return any(isinstance(s, A.Label) and s.name not in self.continue_labels
                   for s in block.statements)

    def _goto_target(self, name: str):
        """Resolve a Lua goto label to a dispatcher case or a loop continue."""
        best = None  # (depth, is_dispatch, kind, payload)
        for machine in self.dispatchers:
            if name in machine.cases:
                cand = (machine.depth, 1, "dispatch", machine)
                if best is None or cand[:2] > best[:2]:
                    best = cand
        for i, label in enumerate(self.continue_labels):
            if label == name:
                cand = (self.continue_depths[i], 0, "continue", self.continue_targets[i])
                if best is None or cand[:2] > best[:2]:
                    best = cand
        return None if best is None else (best[2], best[3])

    def _hoist_locals(self, block: A.Block) -> None:
        """Declare the block's own locals before the dispatcher.

        A `goto` may not jump into the scope of a local (Lua rejects it), so a
        hoisted cell that is still null when a later segment reads it matches
        the original program exactly: the variable is simply not in scope
        there, or it was assigned earlier in the straight-line code.
        """
        for s in block.statements:
            if isinstance(s, A.Local):
                for name in s.names:
                    self._hoist_one(name)
            elif isinstance(s, A.LocalFunction):
                self._hoist_one(s.name)

    def _hoist_one(self, name: str) -> None:
        ref = self.hoisted.get(name)
        if ref is not None and self.scope.lookup(name) is ref:
            return
        java = self.new_java(name)
        self.emit(f"final Cell {java} = Cell.of(null);")
        ref = _Ref("cell", java)
        self.scope.declare(name, ref)
        self.hoisted[name] = ref

    def _dispatch(self, block: A.Block, method_body: bool = False) -> bool:
        """Lower a block with labels into a Java state machine.

            int __pc = 0;
            dispatch: while (true) {
              switch (__pc) {
                case 0: { <statements before the first label>
                          __pc = 1; continue dispatch; }
                case 1: { <statements after the first label> ... }
                default: { break dispatch; }
              }
            }

        Cases are the source-order segments between labels, so straight-line
        Lua falls through by setting `__pc` to the next segment.  A `goto` to
        a label of this (or an enclosing) block sets `__pc`, and `break`s
        inside the block are labelled with the enclosing Lua loop.
        """
        segments: list[tuple[Optional[str], list[A.Stat]]] = []
        label: Optional[str] = None
        current: list[A.Stat] = []
        for s in block.statements:
            if isinstance(s, A.Label):
                if s.name in self.continue_labels:
                    continue
                segments.append((label, current))
                label, current = s.name, []
            else:
                current.append(s)
        segments.append((label, current))

        cases: dict[str, int] = {}
        for i, (name, _stats) in enumerate(segments):
            if name is not None and name not in cases:
                cases[name] = i
        if not cases:
            for s in block.statements:
                self.stat(s)
            return False

        java_label = self.unique("dispatch")
        pc = self.unique("pc")
        saved_hoisted = self.hoisted
        self.hoisted = dict(saved_hoisted)
        self._hoist_locals(block)
        self.emit(f"int {pc} = 0;")
        self.emit(f"{java_label}: while (true) {{")
        self.depth += 1
        self.emit(f"switch ({pc}) {{")
        self.depth += 1
        machine = _Dispatcher(java_label, pc, cases, self.depth)
        self.dispatchers.append(machine)
        try:
            for i, (_name, stats) in enumerate(segments):
                self.emit(f"case {i}: {{")
                self.depth += 1
                for s in stats:
                    self.stat(s)
                if not _segment_terminates(stats):
                    if i == len(segments) - 1:
                        self.emit(f"break {java_label};")
                    else:
                        self.emit(f"{pc} = {i + 1};")
                        self.emit(f"continue {java_label};")
                self.depth -= 1
                self.emit("}")
            self.emit("default: {")
            self.depth += 1
            self.emit(f"break {java_label};")
            self.depth -= 1
            self.emit("}")
        finally:
            self.dispatchers.pop()
            self.hoisted = saved_hoisted
        self.depth -= 1
        self.emit("}")
        self.depth -= 1
        self.emit("}")
        if method_body:
            # The `default` arm can break out of the loop, so this return is
            # reachable for javac and covers every path that falls off the end.
            self.emit("return new Object[0];")
            return True
        return False

    def _local(self, stat: A.Local) -> None:
        values = self.eval_list(stat.exprs, len(stat.names))
        for name, attrib in zip(stat.names,
                                stat.attribs or [""] * len(stat.names)):
            if attrib == "close":
                self.warn(stat, f"local '{name} <close>' has no Java equivalent; "
                                "finalisation is not translated")
            value = values.pop(0)
            hoisted = self.hoisted.get(name)
            if hoisted is not None and self.scope.lookup(name) is hoisted:
                # The cell was declared before the goto dispatcher; assign the
                # value here so re-entering the segment re-runs the initialiser.
                self.emit(f"{hoisted.name}.v = {value};")
                continue
            java = self.new_java(name)
            self.emit(f"final Cell {java} = Cell.of({value});")
            self.scope.declare(name, _Ref("cell", java))

    def _local_function(self, stat: A.LocalFunction) -> None:
        hoisted = self.hoisted.get(stat.name)
        if hoisted is not None and self.scope.lookup(stat.name) is hoisted:
            java = hoisted.name
        else:
            java = self.new_java(stat.name)
            self.emit(f"final Cell {java} = Cell.of(null);")
            self.scope.declare(stat.name, _Ref("cell", java))
        # Declare before the closure so recursion captures the cell itself.
        closure = self.expr(stat.func)
        self.emit(f"{java}.v = {closure};")

    def _assign(self, stat: A.Assign) -> None:
        values = self.eval_list(stat.exprs, len(stat.targets))
        for target in stat.targets:
            value = values.pop(0)
            if isinstance(target, A.Name):
                ref = self.scope.lookup(target.id)
                if ref is None:
                    self.emit(f'LuaRuntime.GLOBALS.put({java_string(target.id)}, {value});')
                else:
                    self.emit(f"{self.cell_expr(ref, target)}.v = {value};")
            elif isinstance(target, A.Index):
                obj = self.expr(target.obj)
                key = self.expr(target.key)
                self.emit(f"LuaRuntime.setIndex({obj}, {key}, {value});")
            else:
                self.warn(stat, "assignment target is not a name or an index")
                self.emit("// unsupported assignment target")

    def _while(self, stat: A.While) -> None:
        loop = self.unique("while")
        self.emit(f"{loop}: while (LuaRuntime.truthy({self.expr(stat.cond)})) {{")
        self.depth += 1
        label = _trailing_label(stat.body)
        if label:
            self.continue_labels.append(label)
            self.continue_targets.append(loop)
            self.continue_depths.append(self.depth)
        self.loops.append(loop)
        self.block(stat.body)
        self.loops.pop()
        if label:
            self.continue_labels.pop()
            self.continue_targets.pop()
            self.continue_depths.pop()
        self.depth -= 1
        self.emit("}")

    def _repeat(self, stat: A.Repeat) -> None:
        loop = self.unique("repeat")
        self.emit(f"{loop}: while (true) {{")
        self.depth += 1
        self.scope.push()
        self.loops.append(loop)
        # A label in the body becomes a dispatcher inside the loop.  Gotoing to
        # the last segment falls out of the dispatcher and then evaluates the
        # `until` condition, exactly like jumping to a label before `until`.
        self._emit_body(stat.body)
        self.loops.pop()
        self.emit(f"if (LuaRuntime.truthy({self.expr(stat.cond)})) {{")
        self.emit("    break;")
        self.emit("}")
        self.scope.pop()
        self.depth -= 1
        self.emit("}")

    def _if(self, stat: A.If) -> None:
        for i, (cond, block) in enumerate(stat.clauses):
            keyword = "if" if i == 0 else "} else if"
            self.emit(f"{keyword} (LuaRuntime.truthy({self.expr(cond)})) {{")
            self.depth += 1
            self.block(block)
            self.depth -= 1
        if stat.orelse is not None:
            self.emit("} else {")
            self.depth += 1
            self.block(stat.orelse)
            self.depth -= 1
        self.emit("}")

    def _numeric_for(self, stat: A.NumericFor) -> None:
        start = self.expr(stat.start)
        stop = self.expr(stat.stop)
        step = self.expr(stat.step) if stat.step is not None else "Double.valueOf(1.0)"
        prep = self.unique("for")
        counter = self.unique("idx")
        cell = self.new_java(stat.name)
        self.emit("{")
        self.depth += 1
        self.emit(f"final Object[] {prep} = LuaRuntime.forPrep({start}, {stop}, {step});")
        self.emit(f"final double {prep}_stop = ((Double) {prep}[1]).doubleValue();")
        self.emit(f"final double {prep}_step = ((Double) {prep}[2]).doubleValue();")
        self.emit(f"final Cell {counter} = Cell.of({prep}[0]);")
        loop = self.unique("for")
        self.emit(f"{loop}: for (; LuaRuntime.numForTest({counter}.v, {prep}_stop, {prep}_step); "
                  f"{counter}.v = Double.valueOf(((Double) {counter}.v).doubleValue() + {prep}_step)) {{")
        self.depth += 1
        self.emit(f"final Cell {cell} = Cell.of({counter}.v);")
        self.scope.push()
        self.scope.declare(stat.name, _Ref("cell", cell))
        label = _trailing_label(stat.body)
        if label:
            self.continue_labels.append(label)
            self.continue_targets.append(loop)
            self.continue_depths.append(self.depth)
        self.loops.append(loop)
        if self._has_real_label(stat.body):
            self._dispatch(stat.body)
        else:
            for s in stat.body.statements:
                self.stat(s)
        self.loops.pop()
        if label:
            self.continue_labels.pop()
            self.continue_targets.pop()
            self.continue_depths.pop()
        self.scope.pop()
        self.depth -= 1
        self.emit("}")
        self.depth -= 1
        self.emit("}")

    def _generic_for(self, stat: A.GenericFor) -> None:
        if not stat.exprs:
            prepped = ["new Object[0]"]
        else:
            prepped = []
            for i, e in enumerate(stat.exprs):
                last = i == len(stat.exprs) - 1
                if last and self.is_multi(e):
                    prepped.append(self.expr(e, array=True))
                else:
                    prepped.append(self.expr(e))
        it = self.unique("it")
        vals = self.unique("vals")
        self.emit("{")
        self.depth += 1
        self.emit(f"final Object[] {it} = LuaRuntime.iterInit({', '.join(prepped)});")
        loop = self.unique("for")
        self.emit(f"{loop}: while (true) {{")
        self.depth += 1
        self.emit(f"final Object[] {vals} = LuaRuntime.iterNext({it});")
        self.emit(f"if ({vals} == null) {{")
        self.emit("    break;")
        self.emit("}")
        self.emit("{")
        self.depth += 1
        self.scope.push()
        for i, name in enumerate(stat.names):
            java = self.new_java(name)
            self.emit(f"final Cell {java} = Cell.of({vals}.length > {i} ? {vals}[{i}] : null);")
            self.scope.declare(name, _Ref("cell", java))
        label = _trailing_label(stat.body)
        if label:
            self.continue_labels.append(label)
            self.continue_targets.append(loop)
            self.continue_depths.append(self.depth)
        self.loops.append(loop)
        if self._has_real_label(stat.body):
            self._dispatch(stat.body)
        else:
            for s in stat.body.statements:
                self.stat(s)
        self.loops.pop()
        if label:
            self.continue_labels.pop()
            self.continue_targets.pop()
            self.continue_depths.pop()
        self.scope.pop()
        self.depth -= 1
        self.emit("}")
        self.depth -= 1
        self.emit("}")
        self.depth -= 1
        self.emit("}")

    def _return(self, stat: A.Return) -> None:
        if not stat.exprs:
            self.emit("return new Object[0];")
            return
        parts = []
        for i, e in enumerate(stat.exprs):
            if i == len(stat.exprs) - 1 and self.is_multi(e):
                parts.append(self.expr(e, array=True))
            else:
                value = self.expr(e)
                parts.append("(Object) null" if value == "null" else value)
        if len(parts) == 1 and parts[0] == "(Object) null":
            self.emit("return new Object[] {null};")
            return
        self.emit(f"return LuaRuntime.ret({', '.join(parts)});")

    # -- expressions -------------------------------------------------------
    def cell_expr(self, ref: _Ref, node: A.Node) -> str:
        if ref.kind == "cell":
            return ref.name
        if ref.kind == "up":
            return f"up[{ref.name}]"
        self.warn(node, "internal: global used as a cell")
        return "Cell.of(null)"

    def lookup_value(self, name: str, node: A.Node) -> str:
        ref = self.scope.lookup(name)
        if ref is None:
            return f'LuaRuntime.global({java_string(name)})'
        return self.cell_expr(ref, node) + ".v"

    @staticmethod
    def is_multi(expr) -> bool:
        return isinstance(expr, (A.Call, A.MethodCall, A.Vararg))

    def eval_list(self, exprs: list[A.Expr], wanted: int) -> list[str]:
        """Evaluate an expression list; the final call/vararg expands."""
        if not exprs:
            return ["null"] * wanted
        out: list[str] = []
        for i, e in enumerate(exprs):
            last = i == len(exprs) - 1
            if last and self.is_multi(e):
                arr = self.unique("multi")
                self.emit(f"final Object[] {arr} = {self.expr(e, array=True)};")
                for k in range(wanted - len(out)):
                    out.append(f"({arr}.length > {k} ? {arr}[{k}] : null)")
            elif last:
                value = self.unique("v")
                self.emit(f"final Object {value} = {self.expr(e)};")
                out.append(value)
            else:
                value = self.unique("v")
                self.emit(f"final Object {value} = {self.expr(e)};")
                out.append(value)
        while len(out) < wanted:
            out.append("null")
        return out[:wanted]

    def expr(self, expr, array: bool = False) -> str:
        java = self._expr(expr, array)
        return java

    def _expr(self, expr, array: bool = False) -> str:
        if isinstance(expr, A.Nil):
            return "null"
        if isinstance(expr, A.Bool):
            return "Boolean.TRUE" if expr.value else "Boolean.FALSE"
        if isinstance(expr, A.Number):
            return java_number(float(expr.value))
        if isinstance(expr, A.Str):
            return java_string(expr.value)
        if isinstance(expr, A.Vararg):
            return "varargs" if array else "LuaRuntime.one(varargs)"
        if isinstance(expr, A.Name):
            return self.lookup_value(expr.id, expr)
        if isinstance(expr, A.Paren):
            return self.expr(expr.inner)
        if isinstance(expr, A.Index):
            obj = self.expr(expr.obj)
            key = self.expr(expr.key)
            return f"LuaRuntime.index({obj}, {key})"
        if isinstance(expr, A.FunctionExpr):
            return self._function(expr)
        if isinstance(expr, A.Table):
            return self._table(expr)
        if isinstance(expr, A.Call):
            return self._call(expr, array)
        if isinstance(expr, A.MethodCall):
            obj = self.expr(expr.obj)
            args = self._arg_array(expr.args)
            call = f'LuaRuntime.method({obj}, {java_string(expr.name)}, {args})'
            return call if array else f"LuaRuntime.one({call})"
        if isinstance(expr, A.BinOp):
            return self._binop(expr)
        if isinstance(expr, A.UnOp):
            return self._unop(expr)
        self.warn(expr, f"unsupported expression {type(expr).__name__}")
        return "null"

    def _arg_array(self, args: list[A.Expr]) -> str:
        if not args:
            return "new Object[0]"
        parts = []
        for i, e in enumerate(args):
            last = i == len(args) - 1
            if last and self.is_multi(e):
                parts.append(self.expr(e, array=True))
            else:
                value = self.expr(e)
                parts.append("(Object) null" if value == "null" else value)
        return f"LuaRuntime.args({', '.join(parts)})"

    def _call(self, expr: A.Call, array: bool) -> str:
        func = expr.func
        args = self._arg_array(expr.args)
        # global function: print(x), pairs(t), ...
        if isinstance(func, A.Name) and self.scope.lookup(func.id) is None:
            call = f'LuaRuntime.std({java_string(func.id)}, {args})'
            return call if array else f"LuaRuntime.one({call})"
        # library function: string.format(...), math.floor(...)
        if isinstance(func, A.Index) and isinstance(func.key, A.Str) \
                and isinstance(func.obj, A.Name) \
                and func.obj.id in STD_LIBS and self.scope.lookup(func.obj.id) is None:
            call = (f'LuaRuntime.std({java_string(func.obj.id)}, '
                    f'{java_string(func.key.value)}, {args})')
            return call if array else f"LuaRuntime.one({call})"
        call = f"LuaRuntime.call({self.expr(func)}, {args})"
        return call if array else f"LuaRuntime.one({call})"

    def _table(self, expr: A.Table) -> str:
        rows: list[str] = []
        for i, f in enumerate(expr.fields):
            last = i == len(expr.fields) - 1
            if f.kind == "item":
                if f.value is None:
                    continue
                if last and self.is_multi(f.value):
                    rows.append(f"{{LuaRuntime.EXPAND, {self.expr(f.value, array=True)}}}")
                else:
                    rows.append(f"{{null, {self.expr(f.value)}}}")
            elif f.kind == "named":
                key = f.key.value if isinstance(f.key, A.Str) else str(getattr(f.key, "value", ""))
                rows.append(f"{{{java_string(key)}, {self.expr(f.value)}}}")
            else:  # keyed
                rows.append(f"{{{self.expr(f.key)}, {self.expr(f.value)}}}")
        if not rows:
            return "LuaRuntime.table(new Object[0][])"
        return "LuaRuntime.table(new Object[][] {" + ", ".join(rows) + "})"

    def _binop(self, expr: A.BinOp) -> str:
        op = expr.op
        left = self.expr(expr.left)
        right = self.expr(expr.right)
        simple = {
            "+": "add", "-": "sub", "*": "mul", "/": "div", "//": "idiv",
            "%": "mod", "^": "pow", "..": "concat", "&": "band", "|": "bor",
            "~": "bxor", "<<": "shl", ">>": "shr",
        }
        if op in simple:
            return f"LuaRuntime.{simple[op]}({left}, {right})"
        compare = {
            "==": "eq", "~=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge",
        }
        if op in compare:
            return f"LuaRuntime.{compare[op]}({left}, {right})"
        if op in ("and", "or"):
            return (f"LuaRuntime.{op}({left}, "
                    "new java.util.function.Supplier<Object>() {\n"
                    "            public Object get() {\n"
                    f"                return {right};\n"
                    "            }\n"
                    f"        }})")
        self.warn(expr, f"unsupported operator '{op}'")
        return "null"

    def _unop(self, expr: A.UnOp) -> str:
        operand = self.expr(expr.operand)
        if expr.op == "-":
            return f"LuaRuntime.unm({operand})"
        if expr.op == "not":
            return f"LuaRuntime.not_({operand})"
        if expr.op == "#":
            return f"LuaRuntime.len({operand})"
        if expr.op == "~":
            return f"LuaRuntime.bnot({operand})"
        self.warn(expr, f"unsupported unary operator '{expr.op}'")
        return "null"

    # -- functions ---------------------------------------------------------
    def _function(self, expr: A.FunctionExpr) -> str:
        outer = self
        captures: list[tuple[str, str]] = []
        for name in free_names(expr):
            ref = outer.scope.lookup(name)
            if ref is not None:
                captures.append((name, outer.cell_expr(ref, expr)))

        self.fn_count += 1
        index = self.fn_count
        fn_name = f"fn{index}"
        closure_name = f"closure{index}"

        # Emit the body with a fresh emitter state, then restore.
        saved = (self.lines, self.depth, self.scope, self.upmap,
                 self.used_java.copy(), self.uid, self.continue_labels,
                 self.continue_targets, self.continue_depths, self.loops,
                 self.dispatchers, self.hoisted)
        self.lines = []
        self.depth = 1
        self.scope = _Scope()
        self.upmap = {name: i for i, (name, _) in enumerate(captures)}
        self.used_java = {"args", "up", "varargs"}
        self.uid = 0
        self.continue_labels = []
        self.continue_targets = []
        self.continue_depths = []
        self.loops = []
        self.dispatchers = []
        self.hoisted = {}

        self.emit(f"private static Object[] {fn_name}(final Cell[] up, final Object[] args) {{")
        self.depth += 1
        self.scope.push()
        for i, (name, _) in enumerate(captures):
            self.scope.declare(name, _Ref("up", str(i)))
        params = list(expr.params)
        if expr.name and ":" in expr.name and (not params or params[0] != "self"):
            params.insert(0, "self")
        self._params(params, expr.body, vararg=expr.vararg)
        terminated = self._emit_body(expr.body, method_body=True)
        if not terminated and not _ends_with_return(expr.body):
            self.emit("return new Object[0];")
        self.scope.pop()
        self.depth -= 1
        self.emit("}")
        body_lines = self.lines

        (self.lines, self.depth, self.scope, self.upmap, used, self.uid,
         self.continue_labels, self.continue_targets, self.continue_depths,
         self.loops, self.dispatchers, self.hoisted) = saved
        self.used_java = used

        up_array = "new Cell[] {" + ", ".join(c for _, c in captures) + "}"
        closure = [
            f"private static LuaFunction {closure_name}(final Cell[] up) {{",
            "    return new LuaFunction() {",
            "        @Override",
            "        public Object[] invoke(Object[] args) {",
            f"            return {fn_name}(up, args);",
            "        }",
            "    };",
            "}",
        ]
        self.methods.append("\n".join(body_lines))
        self.methods.append("\n".join("    " + line for line in closure))
        return f"{closure_name}({up_array})"


# ---------------------------------------------------------------------------
# Small AST helpers
# ---------------------------------------------------------------------------
def _ends_with_return(block: A.Block) -> bool:
    for stat in reversed(block.statements):
        if isinstance(stat, A.Return):
            return True
        if isinstance(stat, A.Empty):
            continue
        if isinstance(stat, A.Label):
            continue
        if isinstance(stat, A.Do):
            return _ends_with_return(stat.body)
        if isinstance(stat, A.If):
            if stat.orelse is None:
                return False
            clauses = list(stat.clauses)
            return all(_ends_with_return(b) for _, b in clauses) and _ends_with_return(stat.orelse)
        return False
    return False


def _segment_terminates(stats: list[A.Stat]) -> bool:
    """True when a dispatcher segment never falls through to the next one."""
    if not stats:
        return False
    last = stats[-1]
    if isinstance(last, (A.Goto, A.Break, A.Return)):
        return True
    return _ends_with_return(A.Block(statements=list(stats)))


def _trailing_label(block: A.Block) -> Optional[str]:
    """`goto continue ... ::continue::` at the end of a loop becomes continue."""
    stats = [s for s in block.statements if not isinstance(s, A.Empty)]
    if stats and isinstance(stats[-1], A.Label):
        return stats[-1].name
    return None
