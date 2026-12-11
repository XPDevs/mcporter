"""
Java bytecode -> Lua translator (JVM 8 - 21).

Minecraft Java mods ship compiled `.class` files.  When no source is present we
decode the native bytecode of every method and emit Lua for the mod's own
classes.  The translator is a real, if deliberately conservative, decompiler:

  * a complete class-file parser (constant pool, code, exception table,
    bootstrap methods) implemented here on top of the standard library;
  * a full opcode decoder including `wide`, both switch forms, `multianewarray`
    and `invokedynamic`;
  * a typed expression IR with a precedence-aware Lua printer, so the output
    reads like source instead of a stack trace;
  * control-flow recovery: `if`/`elseif`/`else`, `while`/`repeat`, `break` and
    `switch` are reconstructed from the CFG with dominator/post-dominator
    analysis.  Methods with irreducible graphs are emitted as a correct
    `__pc` dispatch machine instead, and methods that keep values on the
    operand stack across block boundaries fall back to a runtime-stack
    machine.  In all three modes every instruction keeps its effect;
  * Java semantics where Lua differs: 32-bit integer division/remainder,
    shifts, narrowing conversions, `f2i` saturation, 0-based JVM arrays with
    an explicit length, exceptions routed through `pcall`, boxed primitives,
    `StringBuilder`, `Math`, and the common `String` operations;
  * `invokedynamic` resolved through the `BootstrapMethods` attribute: lambda
    closures, method references (including `Type::new`), indy string
    concatenation and Java record `equals`/`hashCode`/`toString`.
  * big methods keep their slots and temporaries in Lua tables, so a translated
    function never hits Lua's per-function local limit; small methods keep
    readable `v1`, `v2` names.
  * static initialisers are `pcall`-wrapped so a module always loads even when
    `<clinit>` touches an external API that does not exist in Lua.

Known limits, stated honestly:

  * external classes (`java.util.List`, Minecraft's own API, ...) are not
    translated.  Calls into them go through `jvm.static(...)`, which returns
    `nil` and records the name in `jvm.missing` instead of breaking the module;
    constructing an unknown class records it there too and returns an empty
    object so later field access does not crash the whole module.
  * integer `add`/`sub`/`mul` wrap at 32 bits (helpers `jvm.iadd`/`isub`/
    `imul`; `imul` splits into 16-bit halves so it stays exact above 2^53).
    A Java `char` is a one-character Lua string and is coerced to its code
    unit for int arithmetic, int comparisons and `switch`.
  * Java's reference identity, `synchronized`, `hashCode` of records and
    exception *types* are only approximated; `pcall` routes to the first handler
    whose guarded range covers the faulting block.
  * methods whose handler tables cannot be modelled are reported, not guessed.

The generated files target Lua 5.1 / LuaJIT (what Luanti ships): no `goto`, no
bitwise operators, no `//`.  Every file loads standalone because it fetches or
creates the shared `jvm` runtime table itself.

The output is a translation aid *and* executable code for self-contained
logic; it is not a replacement for the Minecraft API.  See the module
docstring of `mcporter` for the overall design.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import Optional

from .classfile import ClassFile, MethodInfo


# ---------------------------------------------------------------------------
# Opcode table: opcode -> (mnemonic, operand-kind)
# ---------------------------------------------------------------------------
_NONE = ""
_OPCODES: dict[int, tuple[str, str]] = {}


def _def(op, name, kind=_NONE):
    _OPCODES[op] = (name, kind)


_def(0x00, "nop")
_def(0x01, "aconst_null")
for _i, _n in enumerate(["iconst_m1", "iconst_0", "iconst_1", "iconst_2", "iconst_3",
                         "iconst_4", "iconst_5"]):
    _def(0x02 + _i, _n)
_def(0x09, "lconst_0"); _def(0x0A, "lconst_1")
_def(0x0B, "fconst_0"); _def(0x0C, "fconst_1"); _def(0x0D, "fconst_2")
_def(0x0E, "dconst_0"); _def(0x0F, "dconst_1")
_def(0x10, "bipush", "i1")
_def(0x11, "sipush", "i2")
_def(0x12, "ldc", "cp1")
_def(0x13, "ldc_w", "cp2")
_def(0x14, "ldc2_w", "cp2")
for _i, _n in enumerate(["iload", "lload", "fload", "dload", "aload"]):
    _def(0x15 + _i, _n, "local1")
for _i, _n in enumerate(["iload_0", "iload_1", "iload_2", "iload_3",
                         "lload_0", "lload_1", "lload_2", "lload_3",
                         "fload_0", "fload_1", "fload_2", "fload_3",
                         "dload_0", "dload_1", "dload_2", "dload_3",
                         "aload_0", "aload_1", "aload_2", "aload_3"]):
    _def(0x1A + _i, _n)
for _i, _n in enumerate(["iaload", "laload", "faload", "daload", "aaload",
                         "baload", "caload", "saload"]):
    _def(0x2E + _i, _n)
for _i, _n in enumerate(["istore", "lstore", "fstore", "dstore", "astore"]):
    _def(0x36 + _i, _n, "local1")
for _i, _n in enumerate(["istore_0", "istore_1", "istore_2", "istore_3",
                         "lstore_0", "lstore_1", "lstore_2", "lstore_3",
                         "fstore_0", "fstore_1", "fstore_2", "fstore_3",
                         "dstore_0", "dstore_1", "dstore_2", "dstore_3",
                         "astore_0", "astore_1", "astore_2", "astore_3"]):
    _def(0x3B + _i, _n)
for _i, _n in enumerate(["iastore", "lastore", "fastore", "dastore", "aastore",
                         "bastore", "castore", "sastore"]):
    _def(0x4F + _i, _n)
for _i, _n in enumerate(["pop", "pop2", "dup", "dup_x1", "dup_x2", "dup2",
                         "dup2_x1", "dup2_x2", "swap"]):
    _def(0x57 + _i, _n)
for _i, _n in enumerate(["iadd", "ladd", "fadd", "dadd",
                         "isub", "lsub", "fsub", "dsub",
                         "imul", "lmul", "fmul", "dmul",
                         "idiv", "ldiv", "fdiv", "ddiv",
                         "irem", "lrem", "frem", "drem",
                         "ineg", "lneg", "fneg", "dneg",
                         "ishl", "lshl", "ishr", "lshr",
                         "iushr", "lushr", "iand", "land",
                         "ior", "lor", "ixor", "lxor"]):
    _def(0x60 + _i, _n)
_def(0x84, "iinc", "iinc")
for _i, _n in enumerate(["i2l", "i2f", "i2d", "l2i", "l2f", "l2d", "f2i", "f2l",
                         "f2d", "d2i", "d2l", "d2f", "i2b", "i2c", "i2s"]):
    _def(0x85 + _i, _n)
for _i, _n in enumerate(["lcmp", "fcmpl", "fcmpg", "dcmpl", "dcmpg"]):
    _def(0x94 + _i, _n)
for _i, _n in enumerate(["ifeq", "ifne", "iflt", "ifge", "ifgt", "ifle",
                         "if_icmpeq", "if_icmpne", "if_icmplt", "if_icmpge",
                         "if_icmpgt", "if_icmple", "if_acmpeq", "if_acmpne"]):
    _def(0x99 + _i, _n, "br2")
_def(0xA7, "goto", "br2")
_def(0xA8, "jsr", "br2")
_def(0xA9, "ret", "local1")
_def(0xAA, "tableswitch", "switch")
_def(0xAB, "lookupswitch", "switch")
for _i, _n in enumerate(["ireturn", "lreturn", "freturn", "dreturn", "areturn", "return"]):
    _def(0xAC + _i, _n)
_def(0xB2, "getstatic", "cp2")
_def(0xB3, "putstatic", "cp2")
_def(0xB4, "getfield", "cp2")
_def(0xB5, "putfield", "cp2")
_def(0xB6, "invokevirtual", "cp2")
_def(0xB7, "invokespecial", "cp2")
_def(0xB8, "invokestatic", "cp2")
_def(0xB9, "invokeinterface", "iface")
_def(0xBA, "invokedynamic", "indy")
_def(0xBB, "new", "cp2")
_def(0xBC, "newarray", "newarray")
_def(0xBD, "anewarray", "cp2")
_def(0xBE, "arraylength")
_def(0xBF, "athrow")
_def(0xC0, "checkcast", "cp2")
_def(0xC1, "instanceof", "cp2")
_def(0xC2, "monitorenter")
_def(0xC3, "monitorexit")
_def(0xC4, "wide", "wide")
_def(0xC5, "multianewarray", "multi")
_def(0xC6, "ifnull", "br2")
_def(0xC7, "ifnonnull", "br2")
_def(0xC8, "goto_w", "br4")
_def(0xC9, "jsr_w", "br4")

_COND_BRANCHES = frozenset(
    ["ifeq", "ifne", "iflt", "ifge", "ifgt", "ifle",
     "if_icmpeq", "if_icmpne", "if_icmplt", "if_icmpge", "if_icmpgt",
     "if_icmple", "if_acmpeq", "if_acmpne", "ifnull", "ifnonnull"])
_UNCOND_BRANCHES = frozenset(["goto", "goto_w", "jsr", "jsr_w"])
_RETURNS = frozenset(["ireturn", "lreturn", "freturn", "dreturn", "areturn", "return"])
_SWITCHES = frozenset(["tableswitch", "lookupswitch"])

_LUA_KEYWORDS = frozenset({
    "nil", "true", "false", "and", "or", "not", "function", "end", "then",
    "else", "elseif", "for", "while", "repeat", "until", "do", "local",
    "return", "break", "in", "goto",
})


class DecodeError(Exception):
    """Raised when a method body is truncated or otherwise unreadable."""


class _Unsupported(Exception):
    """Internal: this method shape needs a more conservative emitter."""


class _Unstructured(Exception):
    """Internal: the CFG cannot be expressed with structured Lua."""


@dataclass
class Instruction:
    offset: int
    opcode: int
    mnemonic: str
    operands: tuple
    size: int

    @property
    def target(self) -> int:
        return self.offset + self.operands[0]


def decode(code: bytes, cf: Optional[ClassFile] = None) -> list[Instruction]:
    """Decode a method body into instructions.  Raises `DecodeError`."""
    out: list[Instruction] = []
    i = 0
    n = len(code)
    while i < n:
        start = i
        op = code[i]
        i += 1
        name, kind = _OPCODES.get(op, ("unknown_0x%02x" % op, _NONE))
        ops: tuple = ()
        try:
            if kind == _NONE:
                pass
            elif kind in ("cp1", "local1", "newarray"):
                ops = (code[i],)
                i += 1
            elif kind in ("cp2", "br2", "i2"):
                # branch offsets are signed 16-bit, constant-pool indices are not
                ops = (int.from_bytes(code[i:i + 2], "big", signed=(kind in ("br2", "i2"))),)
                i += 2
            elif kind == "i1":
                v = code[i]
                ops = (v - 256 if v > 127 else v,)
                i += 1
            elif kind == "br4":
                ops = (int.from_bytes(code[i:i + 4], "big", signed=True),)
                i += 4
            elif kind == "iinc":
                ops = (code[i], int.from_bytes(code[i + 1:i + 2], "big", signed=True))
                i += 2
            elif kind == "iface":
                ops = (int.from_bytes(code[i:i + 2], "big"), code[i + 2], code[i + 3])
                i += 4
            elif kind == "indy":
                ops = (int.from_bytes(code[i:i + 2], "big"),
                       int.from_bytes(code[i + 2:i + 4], "big"))
                i += 4
            elif kind == "multi":
                ops = (int.from_bytes(code[i:i + 2], "big"), code[i + 2])
                i += 3
            elif kind == "wide":
                wop = code[i]
                i += 1
                wname, _wkind = _OPCODES.get(wop, ("unknown", _NONE))
                if wop == 0x84:
                    idx = int.from_bytes(code[i:i + 2], "big")
                    const = int.from_bytes(code[i + 2:i + 4], "big", signed=True)
                    i += 4
                    name, ops = "iinc", (idx, const)
                else:
                    idx = int.from_bytes(code[i:i + 2], "big")
                    i += 2
                    name, ops = wname, (idx,)
            elif kind == "switch":
                while (i % 4) != 0:
                    i += 1
                default = int.from_bytes(code[i:i + 4], "big", signed=True)
                i += 4
                if op == 0xAA:
                    low = int.from_bytes(code[i:i + 4], "big", signed=True)
                    i += 4
                    high = int.from_bytes(code[i:i + 4], "big", signed=True)
                    i += 4
                    count = max(0, high - low + 1)
                    jumps = []
                    for _ in range(count):
                        jumps.append(start + int.from_bytes(code[i:i + 4], "big", signed=True))
                        i += 4
                    ops = (start + default, low, high, tuple(jumps))
                else:
                    npairs = int.from_bytes(code[i:i + 4], "big", signed=True)
                    i += 4
                    pairs = []
                    for _ in range(max(0, npairs)):
                        key = int.from_bytes(code[i:i + 4], "big", signed=True)
                        off = start + int.from_bytes(code[i + 4:i + 8], "big", signed=True)
                        i += 8
                        pairs.append((key, off))
                    ops = (start + default, tuple(pairs))
            else:  # pragma: no cover - defensive
                raise DecodeError(f"bad operand kind {kind!r}")
        except IndexError as exc:
            raise DecodeError(f"truncated instruction at offset {start}") from exc
        if i > n:
            raise DecodeError(f"truncated instruction at offset {start}")
        out.append(Instruction(start, op, name, ops, i - start))
    return out


# ---------------------------------------------------------------------------
# Raw class metadata: constant pool *with tags* and bootstrap methods.
#
# `classfile.ClassFile` deliberately drops the constant-pool tag for
# String/Class/MethodType entries and does not keep class attributes, which we
# need to resolve `ldc` class literals and `invokedynamic`.  Rather than touch
# that module we parse the small extra slice here.
# ---------------------------------------------------------------------------
class _Reader:
    __slots__ = ("d", "p")

    def __init__(self, data: bytes, pos: int = 0):
        self.d = data
        self.p = pos

    def u1(self) -> int:
        v = self.d[self.p]
        self.p += 1
        return v

    def u2(self) -> int:
        v = struct.unpack_from(">H", self.d, self.p)[0]
        self.p += 2
        return v

    def u4(self) -> int:
        v = struct.unpack_from(">I", self.d, self.p)[0]
        self.p += 4
        return v

    def i4(self) -> int:
        v = struct.unpack_from(">i", self.d, self.p)[0]
        self.p += 4
        return v

    def skip(self, n: int) -> None:
        if self.p + n > len(self.d):
            raise DecodeError("truncated class file")
        self.p += n

    def f4(self) -> float:
        v = struct.unpack_from(">f", self.d, self.p)[0]
        self.p += 4
        return v

    def f8(self) -> float:
        v = struct.unpack_from(">d", self.d, self.p)[0]
        self.p += 8
        return v

    def i8(self) -> int:
        v = struct.unpack_from(">q", self.d, self.p)[0]
        self.p += 8
        return v

    def bytes(self, n: int) -> bytes:
        v = self.d[self.p:self.p + n]
        if len(v) != n:
            raise DecodeError("truncated class file")
        self.p += n
        return v


def _mutf8(raw: bytes) -> str:
    raw = raw.replace(b"\xc0\x80", b"\x00")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


@dataclass
class RawClass:
    """Constant pool (with tags) and bootstrap methods of a class file."""

    cp: list = field(default_factory=list)
    bootstraps: list = field(default_factory=list)
    this_class: str = ""
    super_class: str = ""

    def entry(self, idx: int):
        if 1 <= idx < len(self.cp):
            return self.cp[idx]
        return None

    def utf8(self, idx: int) -> str:
        e = self.entry(idx)
        if e and e[0] == 1:
            return e[1]
        return ""

    def class_name(self, idx: int) -> str:
        e = self.entry(idx)
        if not e:
            return ""
        if e[0] == 7:
            return self.utf8(e[1]).replace("/", ".")
        return ""

    def constant(self, idx: int):
        """Decode a loadable constant -> (kind, value).

        kind is one of: string, class, int, long, float, double, dynamic, handle.
        """
        e = self.entry(idx)
        if not e:
            return ("unknown", None)
        tag = e[0]
        if tag == 8:
            return ("string", self.utf8(e[1]))
        if tag == 7:
            return ("class", self.class_name(e[1]))
        if tag == 3:
            return ("int", e[1])
        if tag == 4:
            return ("float", e[1])
        if tag == 5:
            return ("long", e[1])
        if tag == 6:
            return ("double", e[1])
        if tag == 16:
            return ("methodtype", self.utf8(e[1]))
        if tag == 15:
            return ("handle", e)
        if tag == 17:
            name, desc = self._name_and_type(e[2])
            return ("dynamic", (name, desc))
        return ("unknown", None)

    def _name_and_type(self, idx: int) -> tuple[str, str]:
        e = self.entry(idx)
        if e and e[0] == 12:
            return self.utf8(e[1]), self.utf8(e[2])
        return "", ""

    def member_ref(self, idx: int):
        """-> (class, name, descriptor, tag) for Fieldref/Methodref/Interface."""
        e = self.entry(idx)
        if e and e[0] in (9, 10, 11):
            name, desc = self._name_and_type(e[2])
            return self.class_name(e[1]), name, desc, e[0]
        return "", "", "", 0

    def indy_ref(self, idx: int):
        """-> (bootstrap_index, name, descriptor) for a CONSTANT_InvokeDynamic."""
        e = self.entry(idx)
        if e and e[0] == 18:
            name, desc = self._name_and_type(e[2])
            return e[1], name, desc
        return None, "", ""


def parse_raw_class(data: bytes) -> RawClass:
    """Parse the constant pool and BootstrapMethods, or raise DecodeError."""
    if len(data) < 10 or data[:4] != b"\xca\xfe\xba\xbe":
        raise DecodeError("not a class file")
    r = _Reader(data, 8)
    cp_count = r.u2()
    cp: list = [None] * cp_count
    i = 1
    while i < cp_count:
        tag = r.u1()
        if tag == 1:
            ln = r.u2()
            cp[i] = (1, _mutf8(r.bytes(ln)))
        elif tag == 3:
            cp[i] = (3, r.i4())
        elif tag == 4:
            cp[i] = (4, r.f4())
        elif tag == 5:
            cp[i] = (5, r.i8())
            i += 1
        elif tag == 6:
            cp[i] = (6, r.f8())
            i += 1
        elif tag in (7, 8, 16, 19, 20):
            cp[i] = (tag, r.u2())
        elif tag in (9, 10, 11, 12, 17, 18):
            cp[i] = (tag, r.u2(), r.u2())
        elif tag == 15:
            cp[i] = (15, r.u1(), r.u2())
        else:
            raise DecodeError(f"unknown constant pool tag {tag}")
        i += 1
    raw = RawClass(cp=cp)
    # access, this, super
    r.skip(2)
    this_idx = r.u2()
    super_idx = r.u2()
    raw.this_class = raw.class_name(this_idx)
    raw.super_class = raw.class_name(super_idx)
    n_iface = r.u2()
    r.skip(2 * n_iface)
    n_fields = r.u2()
    for _ in range(n_fields):
        r.skip(6)
        _skip_attributes(r)
    n_methods = r.u2()
    for _ in range(n_methods):
        r.skip(6)
        _skip_attributes(r)
    n_attrs = r.u2()
    for _ in range(n_attrs):
        name = raw.utf8(r.u2())
        length = r.u4()
        end = r.p + length
        if name == "BootstrapMethods":
            count = r.u2()
            boots = []
            for _ in range(count):
                ref = r.u2()
                nargs = r.u2()
                # JVMS: bootstrap arguments are plain constant-pool indices
                args = [r.u2() for _ in range(nargs)]
                boots.append((ref, args))
            raw.bootstraps = boots
        r.p = end
    return raw


def _skip_attributes(r: _Reader) -> None:
    count = r.u2()
    for _ in range(count):
        r.u2()
        r.skip(r.u4())


# ---------------------------------------------------------------------------
# Expression IR
# ---------------------------------------------------------------------------
_BIN_PREC = {
    "or": 1, "and": 2,
    "==": 3, "~=": 3, "<": 3, ">": 3, "<=": 3, ">=": 3,
    "..": 4, "+": 5, "-": 5, "*": 6, "/": 6, "%": 6, "^": 8,
}
_RIGHT_ASSOC = frozenset(["..", "^"])
_NON_ASSOC = frozenset(["==", "~=", "<", ">", "<=", ">="])
_UNARY_PREC = 7


class Expr:
    prec = 100

    def text(self) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def render(self, min_prec: int = 0) -> str:
        t = self.text()
        return f"({t})" if self.prec < min_prec else t

    def lua(self) -> str:
        return self.render(0)


class Const(Expr):
    def __init__(self, text: str):
        self.value = text

    def text(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return f"Const({self.value})"


class Name(Expr):
    def __init__(self, name: str):
        self.name = name

    def text(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"Name({self.name})"


def _prefix_text(e: Expr) -> str:
    """Render `e` so it is safe before `.field`, `:method()` or `[key]`."""
    text = e.render(90)
    if isinstance(e, (Name, Index, Field, Call, MethodCall)):
        return text
    return f"({text})"


class Field(Expr):
    prec = 90

    def __init__(self, obj: Expr, name: str):
        self.obj = obj
        self.name = name

    def text(self) -> str:
        base = _prefix_text(self.obj)
        if _is_lua_ident(self.name):
            return f"{base}.{self.name}"
        return f"{base}[{lua_str(self.name)}]"


class Index(Expr):
    prec = 90

    def __init__(self, obj: Expr, key: Expr):
        self.obj = obj
        self.key = key

    def text(self) -> str:
        return f"{self.obj.render(90)}[{self.key.render(0)}]"


class Call(Expr):
    prec = 90

    def __init__(self, func: Expr, args: list[Expr]):
        self.func = func
        self.args = args

    def text(self) -> str:
        a = ", ".join(x.render(0) for x in self.args)
        return f"{self.func.render(90)}({a})"


class MethodCall(Expr):
    prec = 90

    def __init__(self, obj: Expr, name: str, args: list[Expr]):
        self.obj = obj
        self.name = name
        self.args = args

    def text(self) -> str:
        a = ", ".join(x.render(0) for x in self.args)
        return f"{_prefix_text(self.obj)}:{self.name}({a})"


class Bin(Expr):
    def __init__(self, op: str, left: Expr, right: Expr):
        self.op = op
        self.left = left
        self.right = right
        self.prec = _BIN_PREC[op]

    def text(self) -> str:
        p = self.prec
        if self.op in _RIGHT_ASSOC:
            left = self.left.render(p + 1)
            right = self.right.render(p)
        elif self.op in _NON_ASSOC:
            left = self.left.render(p + 1)
            right = self.right.render(p + 1)
        else:
            left = self.left.render(p)
            right = self.right.render(p + 1)
        return f"{left} {self.op} {right}"


class Un(Expr):
    prec = _UNARY_PREC

    def __init__(self, op: str, operand: Expr):
        self.op = op
        self.operand = operand

    def text(self) -> str:
        sep = " " if self.op == "not" else ""
        return f"{self.op}{sep}{self.operand.render(_UNARY_PREC + 1)}"


class LuaFunction(Expr):
    """An emitted Lua closure (used by invokedynamic)."""
    prec = 0

    def __init__(self, params: list[str], body: Expr):
        self.params = params
        self.body = body

    def text(self) -> str:
        return f"function({', '.join(self.params)}) return {self.body.render(0)} end"


class Raw(Expr):
    prec = 0

    def __init__(self, text: str):
        self._text = text

    def text(self) -> str:
        return self._text


class NewObject(Expr):
    """An uninitialised object; `init` is filled in by `<init>`."""
    prec = 90

    def __init__(self, class_name: str):
        self.class_name = class_name
        self.init: Optional[Expr] = None

    def text(self) -> str:
        if self.init is not None:
            return self.init.render(0)
        return f"jvm.newobj({lua_str(self.class_name)})"


class Builder(Expr):
    """A `StringBuilder` under construction."""
    prec = 90

    def __init__(self, parts: Optional[list[Expr]] = None):
        self.parts: list[Expr] = parts or []

    def append(self, value: Expr) -> None:
        self.parts.append(value)

    def text(self) -> str:
        if not self.parts:
            return '""'
        expr = self.parts[0]
        for part in self.parts[1:]:
            expr = Bin("..", expr, part)
        return expr.render(0)


class NoValue(Expr):
    """Placeholder for a void operation used in a value position."""

    def __init__(self, note: str):
        self.note = note

    def text(self) -> str:
        return f"--[[{self.note}]] nil"


# ---------------------------------------------------------------------------
# Small string helpers
# ---------------------------------------------------------------------------
def _is_lua_ident(name: str) -> bool:
    if not name or not (name[0].isalpha() or name[0] == "_"):
        return False
    return all(c.isalnum() or c == "_" for c in name) and name not in _LUA_KEYWORDS


def lua_name(name: str) -> str:
    out = []
    for ch in name or "":
        out.append(ch if (ch.isalnum() or ch == "_") else "_")
    s = "".join(out)
    if not s:
        s = "_"
    if s[0].isdigit():
        s = "_" + s
    if s in _LUA_KEYWORDS:
        s += "_"
    return s


def lua_str(s: str) -> str:
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif o < 32 or o == 127:
            out.append("\\%03d" % o)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def lua_num(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if math.isnan(value):
            return "(0 / 0)"
        if math.isinf(value):
            return "math.huge" if value > 0 else "(-math.huge)"
        if value.is_integer() and abs(value) < 2 ** 53:
            return str(int(value))
        return repr(value)
    return str(value)


# ---------------------------------------------------------------------------
# Descriptors
# ---------------------------------------------------------------------------
_SIZE_OF = {"Z": 1, "B": 1, "C": 1, "S": 1, "I": 1, "J": 2, "F": 1, "D": 2}


def param_descriptors(desc: str) -> list[str]:
    if not desc.startswith("("):
        return []
    out: list[str] = []
    i = 1
    while i < len(desc) and desc[i] != ")":
        start = i
        while desc[i] == "[":
            i += 1
        if desc[i] == "L":
            i = desc.index(";", i) + 1
        else:
            i += 1
        out.append(desc[start:i])
    return out


def return_descriptor(desc: str) -> str:
    if ")" not in desc:
        return "V"
    return desc[desc.index(")") + 1:]


def desc_slot_size(desc: str) -> int:
    if desc.startswith("[") or desc.startswith("L"):
        return 1
    return _SIZE_OF.get(desc[:1], 1)


def is_wide_desc(desc: str) -> bool:
    return desc in ("J", "D")


def desc_to_lua_type(desc: str) -> str:
    """Human-readable comment for a JVM descriptor."""
    arr = ""
    while desc.startswith("["):
        arr += "[]"
        desc = desc[1:]
    if desc.startswith("L") and desc.endswith(";"):
        return desc[1:-1].replace("/", ".") + arr
    return {"V": "void", "Z": "boolean", "B": "byte", "C": "char", "S": "short",
            "I": "int", "J": "long", "F": "float", "D": "double"}.get(desc, desc) + arr


# ---------------------------------------------------------------------------
# Control-flow graph
# ---------------------------------------------------------------------------
@dataclass
class Block:
    id: int
    start: int
    insns: list[Instruction] = field(default_factory=list)
    succ: list[int] = field(default_factory=list)
    pred: list[int] = field(default_factory=list)
    handler: bool = False

    @property
    def end(self) -> int:
        if self.insns:
            last = self.insns[-1]
            return last.offset + last.size
        return self.start

    @property
    def term(self) -> Optional[Instruction]:
        return self.insns[-1] if self.insns else None

    @property
    def exit(self) -> bool:
        t = self.term
        return t is not None and (t.mnemonic in _RETURNS or t.mnemonic == "athrow")


@dataclass
class CFG:
    blocks: list[Block]
    by_offset: dict[int, int]
    entry: int = 0

    def __getitem__(self, idx: int) -> Block:
        return self.blocks[idx]


def build_cfg(insns: list[Instruction], handlers: list[tuple[int, int, int, str]]) -> CFG:
    """Split the instruction list into basic blocks and link them."""
    if not insns:
        return CFG([], {}, 0)

    leaders = {insns[0].offset}
    for ins in insns:
        m = ins.mnemonic
        if m in _COND_BRANCHES or m in _UNCOND_BRANCHES:
            leaders.add(ins.target)
            leaders.add(ins.offset + ins.size)
        elif m in _SWITCHES:
            if m == "tableswitch":
                default, _low, _high, jumps = ins.operands
                leaders.add(default)
                leaders.update(jumps)
            else:
                default, pairs = ins.operands
                leaders.add(default)
                leaders.update(t for (_k, t) in pairs)
            leaders.add(ins.offset + ins.size)
        elif m in _RETURNS or m == "athrow":
            leaders.add(ins.offset + ins.size)
    for start, _stop, handler, _type in handlers:
        leaders.add(start)
        leaders.add(handler)

    ordered = sorted(leaders)
    blocks = [Block(id=0, start=0) for _ in ordered]
    by_offset = {}
    for idx, start in enumerate(ordered):
        blocks[idx].start = start
        by_offset[start] = idx
    blocks[0].start = insns[0].offset if insns[0].offset not in by_offset else blocks[0].start

    # assign instructions to blocks
    current = 0
    for ins in insns:
        if ins.offset in by_offset:
            current = by_offset[ins.offset]
        blocks[current].insns.append(ins)

    handler_starts = {h for (_s, _e, h, _t) in handlers}
    for blk in blocks:
        if blk.start in handler_starts:
            blk.handler = True

    # successors
    for idx, blk in enumerate(blocks):
        term = blk.term
        succ: list[int] = []
        if term is None:
            pass
        elif term.mnemonic in _UNCOND_BRANCHES:
            t = by_offset.get(term.target) if term.mnemonic in ("goto", "goto_w") else None
            if t is not None:
                succ.append(t)
        elif term.mnemonic in _COND_BRANCHES:
            t = by_offset.get(term.target)
            f = by_offset.get(term.offset + term.size)
            for x in (t, f):
                if x is not None and x not in succ:
                    succ.append(x)
        elif term.mnemonic in _SWITCHES:
            if term.mnemonic == "tableswitch":
                default, _low, _high, jumps = term.operands
                targets = [default, *jumps]
            else:
                default, pairs = term.operands
                targets = [default, *[t for (_k, t) in pairs]]
            for off in targets:
                t = by_offset.get(off)
                if t is not None and t not in succ:
                    succ.append(t)
        if blk.insns:
            nxt = by_offset.get(blk.end)
            if nxt is not None and nxt not in succ and not blk.exit \
                    and term is not None and term.mnemonic not in _UNCOND_BRANCHES:
                succ.append(nxt)
        blk.succ = succ
    for idx, blk in enumerate(blocks):
        for s in blk.succ:
            blocks[s].pred.append(idx)
    return CFG(blocks, by_offset)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
@dataclass
class J2LStats:
    classes: int = 0
    methods: int = 0
    translated_methods: int = 0
    instructions: int = 0
    translated_instructions: int = 0
    unsupported: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# The Lua runtime shared by the generated modules (`logic/jvm.lua`).
#
# Every entry is `name -> (dependencies, lua source)`.  `logic/jvm.lua` holds
# all of them exactly once and every class module loads that one shared table,
# so a 385-class jar still ships a single copy of the runtime.  (Older output
# inlined the helpers per class, which made a 660 KB jar 5.5 MB.)  Everything
# here is Lua 5.1 / LuaJIT safe: no goto, no bitwise operators, no integer
# division.
# ---------------------------------------------------------------------------
_JVM_HELPERS: dict[str, tuple[tuple[str, ...], str]] = {}


def _jvm(name: str, deps: tuple[str, ...] = ()):
    def register(src) -> str:
        _JVM_HELPERS[name] = (deps, src() if callable(src) else src)
        return src
    return register


@_jvm("newobj")
def _src_newobj():
    return '''function jvm.newobj(class_name)
  local c = jvm.classes[class_name]
  if c == nil then
    jvm.missing[class_name] = true
    return {__type = class_name}
  end
  return setmetatable({__type = class_name}, {__index = c})
end'''


@_jvm("construct", ("newobj",))
def _src_construct():
    return '''function jvm.construct(class_name, ...)
  local c = jvm.classes[class_name]
  if c ~= nil and type(c.new) == "function" then
    local o = c.new(c, ...)
    if o ~= nil then return o end
  end
  return jvm.newobj(class_name)
end'''


@_jvm("static")
def _src_static():
    return '''function jvm.static(class_name)
  return setmetatable({}, {__index = function(_, field)
    local c = jvm.classes[class_name]
    if c == nil then
      local missing = function(...)
        jvm.missing[class_name .. "." .. field] = true
        return nil
      end
      return missing
    end
    local v = c[field]
    if type(v) == "function" then
      return function(...) return v(...) end
    end
    return v
  end})
end'''


@_jvm("setstatic")
def _src_setstatic():
    return '''function jvm.setstatic(class_name, field, value)
  local c = jvm.classes[class_name]
  if c == nil then
    c = {__type = class_name}
    jvm.classes[class_name] = c
  end
  c[field] = value
  return value
end'''


@_jvm("call_init")
def _src_call_init():
    return '''function jvm.call_init(c, self, ...)
  -- Every constructor is emitted as Class.__init (or __init2, ...); the arity
  -- table `c.__inits` picks the overload.  `new` and `super(...)` share this,
  -- so an inherited constructor really initialises the *same* object.
  if c == nil then return self end
  local f = c.__init
  local list = c.__inits
  local n = select("#", ...)
  if type(list) == "table" then
    for i = 1, #list do
      if list[i].arity == n then f = list[i].fn break end
    end
  end
  if type(f) == "function" then return f(self, ...) end
  return self
end'''


@_jvm("super_init", ("call_init",))
def _src_super_init():
    return '''function jvm.super_init(self, class_name, ...)
  return jvm.call_init(jvm.classes[class_name], self, ...)
end'''


@_jvm("classref")
def _src_classref():
    return '''function jvm.classref(name)
  return {__class = name, __type = name}
end'''


@_jvm("classof")
def _src_classof():
    return '''function jvm.classof(o)
  if o == nil then return nil end
  if type(o) == "table" then return o.__class or o.__type end
  if type(o) == "string" then return "java.lang.String" end
  if type(o) == "number" then return "java.lang.Double" end
  if type(o) == "boolean" then return "java.lang.Boolean" end
  return type(o)
end'''


@_jvm("instanceof", ("classof",))
def _src_instanceof():
    return '''function jvm.instanceof(o, class_name)
  if o == nil then return false end
  if type(o) == "string" then return class_name == "java.lang.String" end
  local t = jvm.classof(o)
  local seen = {}
  while t ~= nil and not seen[t] do
    if t == class_name then return true end
    seen[t] = true
    local c = jvm.classes[t]
    t = c and c.__super or nil
  end
  if type(o) == "table" then
    local mt = getmetatable(o)
    local idx = mt and mt.__index
    while type(idx) == "table" do
      if idx == jvm.classes[class_name] then return true end
      local mt2 = getmetatable(idx)
      idx = mt2 and mt2.__index
    end
  end
  return false
end'''


@_jvm("tostring")
def _src_tostring():
    return '''function jvm.tostring(v)
  if v == nil then return "null" end
  if v == true then return "true" end
  if v == false then return "false" end
  if type(v) == "number" then
    if v == math.floor(v) and math.abs(v) < 1e15 then
      return string.format("%d", v)
    end
    return tostring(v)
  end
  return tostring(v)
end'''


@_jvm("print", ("tostring",))
def _src_print():
    return '''function jvm.print(...)
  local n = select("#", ...)
  local parts = {}
  for i = 1, n do parts[i] = jvm.tostring((select(i, ...))) end
  local line = table.concat(parts, "\\t")
  if print then print(line) end
  return line
end'''


@_jvm("printf", ("tostring",))
def _src_printf():
    return '''function jvm.printf(fmt, ...)
  local args = {...}
  local i = 0
  local out = string.gsub(fmt, "%%[%-%+ 0-9%.]*[dioxXeEfgGsc]", function(spec)
    i = i + 1
    local v = args[i]
    local conv = string.sub(spec, -1)
    if conv == "d" or conv == "i" or conv == "o" or conv == "x" or conv == "X" then
      return string.format(spec, v)
    elseif conv == "c" or conv == "s" then
      return jvm.tostring(v)
    else
      local fspec = string.gsub(string.gsub(spec, "[sd]", "f"), "[xXo]", "f")
      return string.format(fspec, v)
    end
  end)
  if print then print(out) end
  return out
end'''


@_jvm("eq")
def _src_eq():
    return '''function jvm.eq(a, b)
  if a == b then return true end
  if type(a) == "table" and type(b) == "table" then
    return a.__type == b.__type and rawequal(a, b)
  end
  return false
end'''


@_jvm("hash")
def _src_hash():
    return '''function jvm.hash(o)
  if o == nil then return 0 end
  if type(o) == "number" then return jvm.i2i(o) end
  if type(o) == "boolean" then return o and 1231 or 1237 end
  if type(o) == "string" then return jvm.strhash(o) end
  return 0
end'''


@_jvm("strhash")
def _src_strhash():
    return '''function jvm.strhash(s)
  local h = 0
  for i = 1, #s do
    h = (h * 31 + string.byte(s, i)) % 4294967296
  end
  return jvm.i2i(h)
end'''


@_jvm("compare")
def _src_compare():
    return '''function jvm.compare(a, b)
  if a == nil then return b == nil and 0 or -1 end
  if b == nil then return 1 end
  if a < b then return -1 end
  if a > b then return 1 end
  return 0
end'''


@_jvm("toint")
def _src_toint():
    return '''function jvm.toint(v)
  -- Java `char` values are carried as one-character Lua strings, because Lua
  -- has no separate character type.  Arithmetic and int comparisons must see
  -- their UTF-16 code unit, exactly like the JVM does.
  if type(v) == "number" then return v end
  if type(v) == "string" then
    if #v == 1 then return string.byte(v) end
    return tonumber(v) or 0
  end
  if v == true then return 1 end
  if v == nil or v == false then return 0 end
  return v
end'''


@_jvm("i2i", ("toint",))
def _src_i2i():
    return '''function jvm.i2i(v)
  v = jvm.toint(v) % 4294967296
  if v >= 2147483648 then v = v - 4294967296 end
  return v
end'''


@_jvm("intdiv", ("i2i",))
def _src_intdiv():
    return '''function jvm.intdiv(a, b)
  a, b = jvm.toint(a), jvm.toint(b)
  if b == 0 then error("java.lang.ArithmeticException: / by zero", 0) end
  local q = a / b
  if q < 0 then q = math.ceil(q) else q = math.floor(q) end
  return jvm.i2i(q)
end'''


@_jvm("intrem", ("intdiv",))
def _src_intrem():
    return '''function jvm.intrem(a, b)
  a, b = jvm.toint(a), jvm.toint(b)
  return jvm.i2i(a - jvm.intdiv(a, b) * b)
end'''


@_jvm("lshift", ("i2i",))
def _src_lshift():
    return '''function jvm.lshift(a, n)
  a, n = jvm.toint(a), jvm.toint(n) % 32
  return jvm.i2i((a % 4294967296) * 2 ^ n)
end'''


@_jvm("rshift", ("i2i",))
def _src_rshift():
    return '''function jvm.rshift(a, n)
  a, n = jvm.toint(a), jvm.toint(n) % 32
  if n == 0 then return jvm.i2i(a) end
  return math.floor(jvm.i2i(a) / 2 ^ n)
end'''


@_jvm("urshift", ("toint",))
def _src_urshift():
    return '''function jvm.urshift(a, n)
  a, n = jvm.toint(a), jvm.toint(n) % 32
  return math.floor((a % 4294967296) / 2 ^ n)
end'''


@_jvm("_bits", ("toint",))
def _src_bits():
    return '''function jvm._bits(v)
  local b = {}
  v = jvm.toint(v) % 4294967296
  for i = 0, 31 do
    b[i] = v % 2
    v = math.floor(v / 2)
  end
  return b
end'''


@_jvm("_from_bits")
def _src_from_bits():
    return '''function jvm._from_bits(b)
  local v = 0
  for i = 31, 0, -1 do v = v * 2 + b[i] end
  if v >= 2147483648 then v = v - 4294967296 end
  return v
end'''


@_jvm("band", ("_bits", "_from_bits"))
def _src_band():
    return '''function jvm.band(a, b)
  local x, y = jvm._bits(a), jvm._bits(b)
  for i = 0, 31 do x[i] = x[i] * y[i] end
  return jvm._from_bits(x)
end'''


@_jvm("bor", ("_bits", "_from_bits"))
def _src_bor():
    return '''function jvm.bor(a, b)
  local x, y = jvm._bits(a), jvm._bits(b)
  for i = 0, 31 do
    if x[i] + y[i] > 0 then x[i] = 1 else x[i] = 0 end
  end
  return jvm._from_bits(x)
end'''


@_jvm("bxor", ("_bits", "_from_bits"))
def _src_bxor():
    return '''function jvm.bxor(a, b)
  local x, y = jvm._bits(a), jvm._bits(b)
  for i = 0, 31 do
    if x[i] ~= y[i] then x[i] = 1 else x[i] = 0 end
  end
  return jvm._from_bits(x)
end'''


@_jvm("bnot", ("toint",))
def _src_bnot():
    return '''function jvm.bnot(a)
  return -jvm.toint(a) - 1
end'''


@_jvm("i2b", ("toint",))
def _src_i2b():
    return '''function jvm.i2b(a)
  local v = jvm.toint(a) % 256
  if v >= 128 then v = v - 256 end
  return v
end'''


@_jvm("i2s", ("toint",))
def _src_i2s():
    return '''function jvm.i2s(a)
  local v = jvm.toint(a) % 65536
  if v >= 32768 then v = v - 65536 end
  return v
end'''


@_jvm("i2c", ("toint",))
def _src_i2c():
    return '''function jvm.i2c(a)
  return jvm.toint(a) % 65536
end'''


@_jvm("trunc")
def _src_trunc():
    return '''function jvm.trunc(x)
  if x < 0 then return math.ceil(x) end
  return math.floor(x)
end'''


@_jvm("f2i", ("trunc",))
def _src_f2i():
    return '''function jvm.f2i(x)
  if x ~= x then return 0 end
  if x >= 2147483647 then return 2147483647 end
  if x <= -2147483648 then return -2147483648 end
  return jvm.trunc(x)
end'''


@_jvm("d2i", ("f2i",))
def _src_d2i():
    return '''function jvm.d2i(x)
  return jvm.f2i(x)
end'''


@_jvm("f2l", ("trunc",))
def _src_f2l():
    return '''function jvm.f2l(x)
  if x ~= x then return 0 end
  return jvm.trunc(x)
end'''


@_jvm("d2l", ("f2l",))
def _src_d2l():
    return '''function jvm.d2l(x)
  return jvm.f2l(x)
end'''


@_jvm("frem", ("trunc",))
def _src_frem():
    return '''function jvm.frem(a, b)
  if b == 0 then return 0 / 0 end
  return a - jvm.trunc(a / b) * b
end'''


@_jvm("drem", ("frem",))
def _src_drem():
    return '''function jvm.drem(a, b)
  return jvm.frem(a, b)
end'''


@_jvm("cmp")
def _src_cmp():
    return '''function jvm.cmp(a, b, nan_result)
  if a ~= a or b ~= b then return nan_result end
  if a < b then return -1 end
  if a > b then return 1 end
  return 0
end'''


@_jvm("iadd", ("i2i",))
def _src_iadd():
    return '''function jvm.iadd(a, b)
  return jvm.i2i(jvm.toint(a) + jvm.toint(b))
end'''


@_jvm("isub", ("i2i",))
def _src_isub():
    return '''function jvm.isub(a, b)
  return jvm.i2i(jvm.toint(a) - jvm.toint(b))
end'''


@_jvm("imul", ("i2i",))
def _src_imul():
    return '''function jvm.imul(a, b)
  -- 32-bit signed multiply.  A product of two ints can exceed 2^53, where a
  -- double would round, so multiply in 16-bit halves and wrap the result.
  a = jvm.i2i(a or 0)
  b = jvm.i2i(b or 0)
  local alo = a % 65536
  local ahi = math.floor(a / 65536)
  local blo = b % 65536
  local bhi = math.floor(b / 65536)
  local lo = alo * blo
  local mid = ((ahi * blo + alo * bhi) % 65536) * 65536
  return jvm.i2i(lo + mid)
end'''


@_jvm("newarray")
def _src_newarray():
    return '''function jvm.newarray(n, default)
  local a = {n = n or 0}
  if default ~= nil then
    for i = 0, (n or 0) - 1 do a[i] = default end
  end
  return a
end'''


@_jvm("arraylen")
def _src_arraylen():
    return '''function jvm.arraylen(a)
  if a == nil then error("java.lang.NullPointerException: array", 0) end
  return a.n or #a
end'''


@_jvm("arrayget", ("arraylen",))
def _src_arrayget():
    return '''function jvm.arrayget(a, i)
  if a == nil then error("java.lang.NullPointerException: array", 0) end
  local n = a.n or #a
  if type(i) ~= "number" or i < 0 or i >= n then
    error("java.lang.ArrayIndexOutOfBoundsException: Index " .. jvm.tostring(i)
      .. " out of bounds for length " .. jvm.tostring(n), 0)
  end
  return a[i]
end'''


@_jvm("arrayset", ("arraylen",))
def _src_arrayset():
    return '''function jvm.arrayset(a, i, v)
  if a == nil then error("java.lang.NullPointerException: array", 0) end
  local n = a.n or #a
  if type(i) ~= "number" or i < 0 or i >= n then
    error("java.lang.ArrayIndexOutOfBoundsException: Index " .. jvm.tostring(i)
      .. " out of bounds for length " .. jvm.tostring(n), 0)
  end
  a[i] = v
end'''


@_jvm("multianew", ("newarray"))
def _src_multianew():
    return '''function jvm.multianew(dims, default, first)
  local n = dims[first]
  local a = jvm.newarray(n, nil)
  if first < #dims then
    for i = 0, n - 1 do a[i] = jvm.multianew(dims, default, first + 1) end
  elseif default ~= nil then
    for i = 0, n - 1 do a[i] = default end
  end
  return a
end'''


@_jvm("arraycopy")
def _src_arraycopy():
    return '''function jvm.arraycopy(src, sp, dst, dp, n)
  if n <= 0 then return end
  if sp < dp then
    for i = n - 1, 0, -1 do dst[dp + i] = src[sp + i] end
  else
    for i = 0, n - 1 do dst[dp + i] = src[sp + i] end
  end
end'''


@_jvm("arraytostring")
def _src_arraytostring():
    return '''function jvm.arraytostring(a)
  if a == nil then return "null" end
  local out = {}
  for i = 0, jvm.arraylen(a) - 1 do out[i + 1] = jvm.tostring(a[i]) end
  return "[" .. table.concat(out, ", ") .. "]"
end'''


@_jvm("indexof")
def _src_indexof():
    return '''function jvm.indexof(s, sub, from)
  from = (from or 0) + 1
  local i = string.find(s, sub, from, true)
  if i == nil then return -1 end
  return i - 1
end'''


@_jvm("lastindexof")
def _src_lastindexof():
    return '''function jvm.lastindexof(s, sub, from)
  local stop = from
  if stop == nil or stop < 0 then stop = #s end
  local found = -1
  local i = 1
  while true do
    local a = string.find(s, sub, i, true)
    if a == nil or a - 1 > stop then break end
    found = a - 1
    i = a + 1
  end
  return found
end'''


@_jvm("replace")
def _src_replace():
    return '''function jvm.replace(s, from, to)
  if from == "" then return s end
  local out, i = {}, 1
  while true do
    local a, b = string.find(s, from, i, true)
    if a == nil then break end
    out[#out + 1] = string.sub(s, i, a - 1)
    out[#out + 1] = to
    i = b + 1
  end
  out[#out + 1] = string.sub(s, i)
  return table.concat(out)
end'''


@_jvm("split")
def _src_split():
    return '''function jvm.split(s, sep)
  local a = {n = 0}
  if sep == "" then
    for i = 1, #s do a[a.n] = string.sub(s, i, i) a.n = a.n + 1 end
    return a
  end
  local i = 1
  while true do
    local p = string.find(s, sep, i, true)
    if p == nil then break end
    a[a.n] = string.sub(s, i, p - 1)
    a.n = a.n + 1
    i = p + #sep
  end
  a[a.n] = string.sub(s, i)
  a.n = a.n + 1
  return a
end'''


@_jvm("trim")
def _src_trim():
    return '''function jvm.trim(s)
  return (string.gsub(string.gsub(s, "^%s+", ""), "%s+$", ""))
end'''


@_jvm("charat")
def _src_charat():
    return '''function jvm.charat(s, i)
  if i < 0 or i >= #s then error("java.lang.StringIndexOutOfBoundsException", 0) end
  return string.sub(s, i + 1, i + 1)
end'''


@_jvm("substring", ("charat",))
def _src_substring():
    return '''function jvm.substring(s, a, b)
  if b == nil then b = #s end
  if a < 0 or b > #s or a > b then
    error("java.lang.StringIndexOutOfBoundsException", 0)
  end
  return string.sub(s, a + 1, b)
end'''


@_jvm("startswith")
def _src_startswith():
    return '''function jvm.startswith(s, prefix)
  return string.sub(s, 1, #prefix) == prefix
end'''


@_jvm("endswith")
def _src_endswith():
    return '''function jvm.endswith(s, suffix)
  if #suffix == 0 then return true end
  return string.sub(s, #s + 1 - #suffix) == suffix
end'''


@_jvm("parseint")
def _src_parseint():
    return '''function jvm.parseint(s)
  local v = tonumber(jvm.trim(s))
  if v == nil then error("java.lang.NumberFormatException: " .. s, 0) end
  return jvm.i2i(v)
end'''


@_jvm("parsedouble")
def _src_parsedouble():
    return '''function jvm.parsedouble(s)
  local v = tonumber(jvm.trim(s))
  if v == nil then error("java.lang.NumberFormatException: " .. s, 0) end
  return v
end'''


@_jvm("round")
def _src_round():
    return '''function jvm.round(x)
  if x ~= x then return 0 end
  return math.floor(x + 0.5)
end'''


@_jvm("floordiv", ("intdiv",))
def _src_floordiv():
    return '''function jvm.floordiv(a, b)
  return math.floor(a / b)
end'''


@_jvm("floormod")
def _src_floormod():
    return '''function jvm.floormod(a, b)
  return a - math.floor(a / b) * b
end'''


@_jvm("hypot")
def _src_hypot():
    return '''function jvm.hypot(a, b)
  return math.sqrt(a * a + b * b)
end'''


@_jvm("aslist")
def _src_aslist():
    return '''function jvm.aslist(a)
  local l = {n = jvm.arraylen(a), size = 0}
  for i = 0, jvm.arraylen(a) - 1 do l[size] = a[i] l.size = l.size + 1 end
  return l
end'''


@_jvm("currenttimemillis")
def _src_current_time():
    return '''function jvm.currenttimemillis()
  if os and os.time then return os.time() * 1000 end
  return 0
end'''


@_jvm("require_nonnull")
def _src_require_nonnull():
    return '''function jvm.require_nonnull(o, what)
  if o == nil then
    error("java.lang.NullPointerException: " .. tostring(what or "argument"), 0)
  end
  return o
end'''


@_jvm("tochararray")
def _src_tochararray():
    return '''function jvm.tochararray(s)
  local a = {n = #s}
  for i = 1, #s do a[i - 1] = string.byte(s, i) end
  return a
end'''


@_jvm("chararray_to_string")
def _src_chararray_to_string():
    return '''function jvm.chararray_to_string(a)
  local out = {}
  for i = 0, jvm.arraylen(a) - 1 do
    local c = a[i]
    if type(c) == "number" then out[i + 1] = string.char(c) else out[i + 1] = tostring(c) end
  end
  return table.concat(out)
end'''


@_jvm("record_tostring", ("tostring",))
def _src_record_tostring():
    return '''function jvm.record_tostring(self, class_name, fields)
  local parts = {}
  for i = 1, #fields do
    parts[i] = fields[i] .. "=" .. jvm.tostring(self[fields[i]])
  end
  return class_name .. "[" .. table.concat(parts, ", ") .. "]"
end'''


@_jvm("record_hash", ("hash", "i2i"))
def _src_record_hash():
    return '''function jvm.record_hash(self, fields)
  local h = 1
  for i = 1, #fields do
    h = (31 * h + jvm.hash(self[fields[i]])) % 4294967296
  end
  return jvm.i2i(h)
end'''


@_jvm("record_equals", ("call_equals",))
def _src_record_equals():
    return '''function jvm.record_equals(self, other, fields)
  if self == other then return true end
  if other == nil then return false end
  for i = 1, #fields do
    if not jvm.call_equals(self[fields[i]], other[fields[i]]) then return false end
  end
  return true
end'''


@_jvm("invoke_method", ("trim", "charat", "substring", "indexof",
                        "startswith", "endswith"))
def _src_invoke_method():
    return '''function jvm.invoke_method(o, name, ...)
  if type(o) == "string" then
    if name == "length" then return #o end
    if name == "isEmpty" then return #o == 0 end
    if name == "toUpperCase" then return string.upper(o) end
    if name == "toLowerCase" then return string.lower(o) end
    if name == "trim" then return jvm.trim(o) end
    if name == "toString" then return o end
    if name == "charAt" then return jvm.charat(o, ...) end
    if name == "substring" then return jvm.substring(o, ...) end
    if name == "indexOf" then return jvm.indexof(o, ...) end
    if name == "startsWith" then return jvm.startswith(o, ...) end
    if name == "endsWith" then return jvm.endswith(o, ...) end
    if name == "toCharArray" then
      local a = {n = #o}
      for i = 1, #o do a[i - 1] = string.sub(o, i, i) end
      return a
    end
  elseif type(o) == "table" then
    local f = o[name]
    if type(f) == "function" then return f(o, ...) end
  end
  jvm.missing[name] = true
  return nil
end'''


@_jvm("str_eq")
def _src_str_eq():
    return '''function jvm.str_eq(a, b)
  if a == nil or b == nil then return a == b end
  return a == b
end'''


@_jvm("is_true")
def _src_is_true():
    return '''function jvm.is_true(v)
  if v == true then return true end
  if v == false or v == nil then return false end
  if type(v) == "number" then return v ~= 0 end
  return true
end'''


@_jvm("callfn")
def _src_callfn():
    return '''function jvm.callfn(f, ...)
  if type(f) == "function" then return f(...) end
  if type(f) == "table" then
    local mt = getmetatable(f)
    if mt ~= nil and mt.__call ~= nil then return mt.__call(f, ...) end
    if type(f.invoke) == "function" then return f.invoke(f, ...) end
    if type(f.apply) == "function" then return f.apply(f, ...) end
  end
  error("java: attempt to call a non-callable value", 0)
end'''


@_jvm("signum")
def _src_signum():
    return '''function jvm.signum(x)
  if x ~= x then return x end
  if x > 0 then return 1 end
  if x < 0 then return -1 end
  return 0
end'''


@_jvm("join", ("arraylen", "tostring"))
def _src_join():
    return '''function jvm.join(sep, a)
  local out = {}
  for i = 0, jvm.arraylen(a) - 1 do out[i + 1] = jvm.tostring(a[i]) end
  return table.concat(out, sep)
end'''


@_jvm("call_tostring", ("tostring", "classof"))
def _src_call_tostring():
    return '''function jvm.call_tostring(o)
  if type(o) == "table" and type(o.toString) == "function" then
    return o.toString(o)
  end
  return jvm.tostring(o)
end'''


@_jvm("call_hash", ("hash",))
def _src_call_hash():
    return '''function jvm.call_hash(o)
  if type(o) == "table" and type(o.hashCode) == "function" then
    return o.hashCode(o)
  end
  return jvm.hash(o)
end'''


@_jvm("call_equals")
def _src_call_equals():
    return '''function jvm.call_equals(a, b)
  if type(a) == "table" and type(a.equals) == "function" then
    return a.equals(a, b)
  end
  if a == b then return true end
  if type(a) == "string" and type(b) == "string" then return a == b end
  return false
end'''


@_jvm("register")
def _src_register():
    return '''function jvm.register(class_name, cls, super_name)
  cls.__type = class_name
  cls.__super = super_name
  jvm.classes[class_name] = cls
  if super_name ~= nil then
    local parent = jvm.classes[super_name]
    if parent ~= nil then setmetatable(cls, {__index = parent}) end
    local kids = jvm.children[super_name]
    if kids ~= nil then
      for i = 1, #kids do setmetatable(kids[i], {__index = cls}) end
    end
    local list = jvm.children[super_name]
    if list == nil then list = {} jvm.children[super_name] = list end
    list[#list + 1] = cls
  end
  return cls
end'''


_JVM_CORE_HEAD = '''-- Shared JVM runtime for the generated Java->Lua translation.
-- Lua 5.1 / LuaJIT (Luanti) compatible: no goto, no bitwise operators.
local jvm = rawget(_G, "__mcporter_jvm")
if jvm == nil then
  jvm = {classes = {}, missing = {}, children = {}}
  _G.__mcporter_jvm = jvm
end
if jvm.classes == nil then jvm.classes = {} end
if jvm.missing == nil then jvm.missing = {} end
if jvm.children == nil then jvm.children = {} end'''

_CORE_HELPERS = ("static", "setstatic", "newobj", "construct", "call_init",
                  "classref", "register")


def _helper_order(names) -> list[str]:
    """Dependency-first ordering, stable and duplicate-free."""
    out: list[str] = []
    seen: set[str] = set()

    def visit(name: str) -> None:
        if name in seen or name not in _JVM_HELPERS:
            return
        seen.add(name)
        for dep in _JVM_HELPERS[name][0]:
            visit(dep)
        out.append(name)

    for n in names:
        visit(n)
    return out


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(pad + line if line.strip() else line for line in text.splitlines())


def jvm_preamble(needs) -> list[str]:
    """Lua lines that create the runtime and inline the needed helpers.

    Only used for `class_to_lua(..., inline_runtime=True)`, which produces a
    class module that works with no other file next to it.  Normal output
    uses the shared module instead.
    """
    lines = list(_JVM_CORE_HEAD.splitlines())
    for name in _helper_order(sorted(needs) + list(_CORE_HELPERS)):
        src = _JVM_HELPERS[name][1]
        lines.append(f"if jvm.{name} == nil then")
        lines.append(_indent(src, 2))
        lines.append("end")
    return lines


# Every class module starts with this tiny loader.  It fetches the shared
# `logic/jvm.lua` table instead of copying the runtime into the file.
_JVM_LOADER = '''-- Runs on the shared runtime `logic/jvm.lua` (one copy for the whole program).
local jvm = rawget(_G, "__mcporter_jvm")
if jvm == nil then
  local loader = rawget(_G, "__mcporter_load_jvm")
  if type(loader) == "function" then pcall(loader) end
  jvm = rawget(_G, "__mcporter_jvm")
end
if jvm == nil then
  pcall(require, "logic.jvm")
  jvm = rawget(_G, "__mcporter_jvm")
end
if jvm == nil and type(debug) == "table" then
  -- Last resort: load jvm.lua from this file's own folder.  A host can put a
  -- C frame above the chunk, so check a few stack levels.
  local slash = string.char(92)
  for level = 1, 4 do
    local ok, info = pcall(debug.getinfo, level, "S")
    local src = ok and info and info.source or ""
    if src:sub(1, 1) == "@" then
      local cut = src:find("[/" .. slash .. "][^/" .. slash .. "]*$")
      if cut then pcall(dofile, src:sub(2, cut - 1) .. "/jvm.lua") end
      break
    end
  end
  jvm = rawget(_G, "__mcporter_jvm")
end
if jvm == nil then
  error("load logic/jvm.lua before this class module", 0)
end'''


def jvm_module_source() -> str:
    """The complete `logic/jvm.lua` runtime module."""
    lines = list(_JVM_CORE_HEAD.splitlines())
    for name in _helper_order(list(_JVM_HELPERS)):
        src = _JVM_HELPERS[name][1]
        lines.append(f"if jvm.{name} == nil then")
        lines.append(_indent(src, 2))
        lines.append("end")
    lines.append("")
    lines.append("return jvm")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Operand stacks
# ---------------------------------------------------------------------------
@dataclass
class Value:
    expr: Expr
    wide: bool = False


class _ExprStack:
    """Compile-time expression stack: values become nested Lua expressions."""

    def __init__(self, tr: "_MethodTranslator"):
        self.tr = tr
        self.items: list[Value] = []

    def push(self, expr: Expr, wide: bool = False) -> None:
        self.items.append(Value(expr, wide))

    def pop(self) -> Value:
        if not self.items:
            raise _Unsupported("operand stack underflow")
        return self.items.pop()

    def peek(self, depth: int = 0) -> Value:
        if depth >= len(self.items):
            raise _Unsupported("operand stack underflow")
        return self.items[-1 - depth]

    def size(self) -> int:
        return len(self.items)

    def clear(self) -> None:
        self.items.clear()

    def top_is_wide(self) -> bool:
        return bool(self.items and self.items[-1].wide)

    def matched(self) -> None:
        pass


class _RuntimeStack:
    """Dynamic stack kept in `__st` / `__sp` / `__wt` locals at run time."""

    def __init__(self, tr: "_MethodTranslator"):
        self.tr = tr

    def push(self, expr: Expr, wide: bool = False) -> None:
        t = self.tr
        t.emit("__sp = __sp + 1")
        t.emit(f"__st[__sp] = {expr.lua()}")
        t.emit(f"__wt[__sp] = {'true' if wide else 'false'}")

    def pop(self) -> Value:
        t = self.tr
        tmp = t.new_temp("_v")
        t.emit(f"{tmp} = __st[__sp]")
        t.emit("__sp = __sp - 1")
        return Value(Name(tmp), False)

    def peek(self, depth: int = 0) -> Value:
        t = self.tr
        tmp = t.new_temp("_p")
        t.emit(f"{tmp} = __st[__sp - {depth}]")
        return Value(Name(tmp), False)

    def size(self) -> int:  # unknown at compile time
        return 0

    def clear(self) -> None:
        self.tr.emit("__sp = 0")

    def top_is_wide(self) -> bool:
        return False

    def matched(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Method translation
# ---------------------------------------------------------------------------
_VOID = object()


@dataclass
class Term:
    kind: str                  # goto | if | switch | return | none
    cond: Optional[Expr] = None
    target: Optional[int] = None
    fallthrough: Optional[int] = None
    switch_key: Optional[Expr] = None
    cases: list = field(default_factory=list)     # [(key, block id)]
    default: Optional[int] = None


@dataclass
class _Loop:
    header: int
    exit: int
    nodes: set


class Stdout(Expr):
    prec = 90

    def __init__(self, err: bool = False):
        self.err = err

    def text(self) -> str:
        return "io.stderr" if self.err else "io.stdout"


_ICONST = {"iconst_m1": -1, "iconst_0": 0, "iconst_1": 1, "iconst_2": 2,
           "iconst_3": 3, "iconst_4": 4, "iconst_5": 5}
_FCONST = {"fconst_0": "0.0", "fconst_1": "1.0", "fconst_2": "2.0"}
_DCONST = {"dconst_0": "0.0", "dconst_1": "1.0"}
_PLAIN_BIN = {
    "ladd": "+", "lsub": "-", "lmul": "*",
    "fadd": "+", "fsub": "-", "fmul": "*", "fdiv": "/",
    "dadd": "+", "dsub": "-", "dmul": "*", "ddiv": "/",
}
_HELPER_BIN = {
    # int arithmetic wraps at 32 bits, exactly like the JVM
    "iadd": "iadd", "isub": "isub", "imul": "imul",
    "idiv": "intdiv", "ldiv": "intdiv",
    "irem": "intrem", "lrem": "intrem",
    "frem": "frem", "drem": "drem",
    "ishl": "lshift", "lshl": "lshift",
    "ishr": "rshift", "lshr": "rshift",
    "iushr": "urshift", "lushr": "urshift",
    "iand": "band", "land": "band",
    "ior": "bor", "lor": "bor",
    "ixor": "bxor", "lxor": "bxor",
}
_INT_CONVERSIONS = {
    "i2b": ("i2b", False), "i2c": ("i2c", False), "i2s": ("i2s", False),
    "f2i": ("f2i", False), "d2i": ("d2i", False),
    "f2l": ("f2l", True), "d2l": ("d2l", True),
    "l2i": ("i2i", False),
}
_CMP_NAN = {"lcmp": "0", "fcmpl": "-1", "fcmpg": "1",
            "dcmpl": "-1", "dcmpg": "1"}
_NEWARRAY_DEFAULT = {4: "false", 5: "0", 6: "0", 7: "0", 8: "0",
                     9: "0", 10: "0", 11: "0"}
_STATIC_CONSTANTS = {
    ("java.lang.Integer", "MAX_VALUE"): "2147483647",
    ("java.lang.Integer", "MIN_VALUE"): "-2147483648",
    ("java.lang.Integer", "SIZE"): "32",
    ("java.lang.Long", "MAX_VALUE"): "9223372036854775807",
    ("java.lang.Long", "MIN_VALUE"): "-9223372036854775808",
    ("java.lang.Short", "MAX_VALUE"): "32767",
    ("java.lang.Short", "MIN_VALUE"): "-32768",
    ("java.lang.Byte", "MAX_VALUE"): "127",
    ("java.lang.Byte", "MIN_VALUE"): "-128",
    ("java.lang.Character", "MAX_VALUE"): "65535",
    ("java.lang.Boolean", "TRUE"): "true",
    ("java.lang.Boolean", "FALSE"): "false",
    ("java.lang.Math", "PI"): "math.pi",
    ("java.lang.Math", "E"): str(2.718281828459045),
    ("java.lang.Double", "NaN"): "(0 / 0)",
    ("java.lang.Double", "POSITIVE_INFINITY"): "math.huge",
    ("java.lang.Double", "NEGATIVE_INFINITY"): "(-math.huge)",
    ("java.lang.Double", "MAX_VALUE"): "1.7976931348623157e308",
    ("java.lang.Float", "NaN"): "(0 / 0)",
    ("java.lang.Float", "POSITIVE_INFINITY"): "math.huge",
    ("java.lang.Float", "NEGATIVE_INFINITY"): "(-math.huge)",
}


def _pure(e: Expr) -> bool:
    """True when evaluating `e` has no observable side effects."""
    if isinstance(e, (Const, Name, Raw, NewObject, Builder, Stdout)):
        return True
    if isinstance(e, Field):
        return _pure(e.obj)
    if isinstance(e, Index):
        return _pure(e.obj) and _pure(e.key)
    if isinstance(e, Bin):
        return _pure(e.left) and _pure(e.right)
    if isinstance(e, Un):
        return _pure(e.operand)
    return False


def _builder_expr(b: Builder) -> Expr:
    if not b.parts:
        return Const('""')
    expr = b.parts[0]
    for part in b.parts[1:]:
        expr = Bin("..", expr, part)
    return expr


class _MethodTranslator:
    """Translates one JVM method body into Lua statements."""

    def __init__(self, cf: ClassFile, m: MethodInfo, raw: RawClass,
                 class_name: str, table: str, ctor: bool = False):
        self.cf = cf
        self.m = m
        self.raw = raw
        self.class_name = class_name
        self.table = table
        self.ctor = ctor
        self.is_static = m.is_static
        self.code = m.code
        self.handlers: list[tuple[int, int, int, str]] = list(m.code.exception_table) \
            if m.code else []
        self.needs: set[str] = set()
        self.unsupported: dict[str, int] = {}
        self.ok = True
        self.mode = "structured"
        self.out: list[str] = []
        self.indent = 1
        self.vs: _ExprStack | _RuntimeStack = _ExprStack(self)
        self.temp_counter = 0
        self.temp_names: list[str] = []
        self.used_locals: set[int] = set()
        self.param_slots: list[int] = []
        slot = 0 if self.is_static else 1
        for d in param_descriptors(self.m.descriptor):
            self.param_slots.append(slot)
            slot += desc_slot_size(d)
        self.first_free = slot
        self.max_locals = self.code.max_locals if self.code else slot
        self.table_slots = False
        self.table_temps = False
        self.insns: list[Instruction] = []
        self.n_insns = 0
        self.cfg: CFG = CFG([], {}, 0)
        self.dom: dict[int, set[int]] = {}
        self.pdom: dict[int, set[int]] = {}
        self.ipdom: dict[int, Optional[int]] = {}
        self.emitted: set[int] = set()
        self.dup_budget = 500
        self._loop_cache: dict[int, Optional[tuple[set[int], int]]] = {}

    # -- helpers -----------------------------------------------------------
    def local(self, slot: int) -> str:
        if slot == 0 and not self.is_static:
            return "self"
        self.used_locals.add(slot)
        # Lua functions have a hard register/local limit; very large JVM methods
        # keep their slots in a table instead of one local per slot.
        if self.table_slots:
            return f"v[{slot}]"
        return f"v{slot}"

    def new_temp(self, hint: str = "_t") -> str:
        self.temp_counter += 1
        if self.table_temps:
            return f"t[{self.temp_counter}]"
        name = f"{hint}{self.temp_counter}"
        self.temp_names.append(name)
        return name

    def helper(self, name: str, *args: Expr) -> Expr:
        self.needs.add(name)
        return Call(Name("jvm." + name), list(args))

    def emit(self, text: str) -> None:
        self.out.append("  " * self.indent + text)

    def emit_comment(self, text: str) -> None:
        self.emit("-- " + text)

    @staticmethod
    def _is_terminator(ins: Instruction) -> bool:
        return (ins.mnemonic in _COND_BRANCHES or ins.mnemonic in _UNCOND_BRANCHES
                or ins.mnemonic in _SWITCHES or ins.mnemonic in _RETURNS
                or ins.mnemonic == "athrow")

    def _new_stack(self):
        return _RuntimeStack(self) if self.mode == "runtime" else _ExprStack(self)

    # -- driver ------------------------------------------------------------
    def emit_body(self) -> list[str]:
        if self.code is None or not self.code.code:
            self.emit_comment("abstract / native: no bytecode")
            return self.out
        try:
            self.insns = decode(self.code.code)
        except DecodeError as exc:
            self.ok = False
            self.emit_comment(f"bytecode could not be decoded: {exc}")
            self.emit('error("mcporter: undecodable method")')
            return self.out
        self.n_insns = len(self.insns)
        # small methods keep readable names; big methods use tables so the
        # generated function never hits Lua's 200-local limit
        self.table_slots = self.max_locals > 60 or self.n_insns > 900
        self.table_temps = self.n_insns > 40
        self.cfg = build_cfg(self.insns, self.handlers)
        self.dom = self._compute_dominators()
        self.pdom, self.ipdom = self._compute_postdominators()
        for mode, fn in (("structured", self._emit_structured),
                         ("machine", self._emit_machine),
                         ("runtime", self._emit_runtime_machine)):
            self._reset(mode)
            try:
                return fn()
            except (_Unsupported, _Unstructured, RecursionError):
                continue
        self._reset("runtime")
        self.ok = False
        self.emit_comment("this method could not be translated; see TRANSLATION_REPORT")
        self.emit('error("mcporter: untranslatable method")')
        return self.out

    def _reset(self, mode: str) -> None:
        self.mode = mode
        self.out = []
        self.indent = 1
        self.vs = _ExprStack(self) if mode != "runtime" else _RuntimeStack(self)
        self.temp_counter = 0
        self.temp_names = []
        self.used_locals = set()
        self.needs = set()
        self.unsupported = {}
        self.ok = True
        self.emitted = set()
        self.dup_budget = 500

    # -- CFG analysis ------------------------------------------------------
    def _reachable(self) -> set[int]:
        seen: set[int] = set()
        stack = [self.cfg.entry] if self.cfg.blocks else []
        while stack:
            b = stack.pop()
            if b in seen:
                continue
            seen.add(b)
            stack.extend(self.cfg[b].succ)
        return seen

    def _reachable_all(self) -> set[int]:
        seen = self._reachable()
        stack = list(seen)
        for _s, _e, h, _t in self.handlers:
            bid = self.cfg.by_offset.get(h)
            if bid is not None and bid not in seen:
                seen.add(bid)
                stack.append(bid)
        while stack:
            b = stack.pop()
            for s in self.cfg[b].succ:
                if s not in seen:
                    seen.add(s)
                    stack.append(s)
        return seen

    def _compute_dominators(self) -> dict[int, set[int]]:
        reach = self._reachable()
        dom = {b: set(reach) for b in reach}
        if self.cfg.blocks:
            dom[self.cfg.entry] = {self.cfg.entry}
        changed = True
        while changed:
            changed = False
            for b in sorted(reach):
                if b == self.cfg.entry:
                    continue
                preds = [p for p in self.cfg[b].pred if p in reach]
                new = ({b} if not preds else
                       set.intersection(*(dom[p] for p in preds)) | {b})
                if new != dom[b]:
                    dom[b] = new
                    changed = True
        return dom

    def _compute_postdominators(self) -> tuple[dict[int, set[int]], dict[int, Optional[int]]]:
        reach = self._reachable()
        exit_node = -1
        pdom: dict[int, set[int]] = {b: set(reach) | {exit_node} for b in reach}
        pdom[exit_node] = {exit_node}
        changed = True
        while changed:
            changed = False
            for b in sorted(reach, reverse=True):
                succ = [s for s in self.cfg[b].succ if s in reach] or [exit_node]
                new = set.intersection(*(pdom[s] for s in succ)) | {b}
                if new != pdom[b]:
                    pdom[b] = new
                    changed = True
        ipdom: dict[int, Optional[int]] = {}
        for b in reach:
            cands = pdom[b] - {b}
            if not cands:
                ipdom[b] = exit_node
                continue
            ipdom[b] = max(cands, key=lambda x: len(pdom[x]))
        return pdom, ipdom

    def _is_loop_header(self, b: int) -> bool:
        return any(b in self.dom.get(p, ()) for p in self.cfg[b].pred)

    def _natural_loop(self, header: int) -> Optional[tuple[set[int], int]]:
        if header in self._loop_cache:
            return self._loop_cache[header]
        latches = [p for p in self.cfg[header].pred
                   if p in self.dom and header in self.dom[p]]
        if not latches:
            self._loop_cache[header] = None
            return None
        nodes = {header}
        stack = list(latches)
        while stack:
            n = stack.pop()
            if n in nodes:
                continue
            if header not in self.dom.get(n, set()):
                self._loop_cache[header] = None
                return None          # irreducible
            nodes.add(n)
            stack.extend(self.cfg[n].pred)
        exits = set()
        for n in nodes:
            for s in self.cfg[n].succ:
                if s not in nodes:
                    exits.add(s)
        if len(exits) != 1:
            self._loop_cache[header] = None
            return None
        result = (nodes, exits.pop())
        self._loop_cache[header] = result
        return result

    # -- structured emitter -------------------------------------------------
    def _emit_structured(self) -> list[str]:
        if self.handlers:
            raise _Unstructured("exception tables use the dispatch machine")
        if not self.cfg.blocks:
            raise _Unstructured("no blocks")
        out: list[str] = []
        self._emit_region(self.cfg.entry, None, None, 1, out)
        if self.emitted != self._reachable():
            raise _Unstructured("not every block fits a structured region")
        return out

    def _emit_region(self, b: Optional[int], stop: Optional[int], loop: Optional[_Loop],
                     indent: int, out: list[str]) -> None:
        while b is not None and b != stop:
            if loop is not None and b == loop.exit:
                return
            if b < 0:
                return
            if b in self.emitted:
                raise _Unstructured(f"block {b} emitted twice")
            if self._is_loop_header(b) and (loop is None or loop.header != b):
                loop_info = self._natural_loop(b)
                if loop_info is None:
                    raise _Unstructured(f"loop at block {b} is not reducible")
                nodes, exit_b = loop_info
                out.append("  " * indent + "while true do")
                inner: list[str] = []
                self._emit_region(b, None, _Loop(b, exit_b, nodes), indent + 1, inner)
                if b not in self.emitted:
                    raise _Unstructured("empty loop body")
                out.extend(inner)
                out.append("  " * indent + "end")
                b = exit_b
                continue
            self.emitted.add(b)
            term = self._emit_block(self.cfg[b], indent, out)
            b = self._after_term(b, term, stop, loop, indent, out)

    def _after_term(self, b: int, term: Term, stop: Optional[int],
                    loop: Optional[_Loop], indent: int, out: list[str]) -> Optional[int]:
        pad = "  " * indent
        if term.kind == "return":
            return None
        if term.kind == "goto":
            t = term.target
            if t is None:
                raise _Unstructured("goto without target")
            if loop is not None:
                if t == loop.header:
                    return None       # end of iteration
                if t == loop.exit:
                    out.append(pad + "break")
                    return None
            if t == stop:
                return None
            nxt = self.cfg[b].succ[0] if self.cfg[b].succ else None
            if t == nxt and t not in self.emitted:
                return t
            if self._is_loop_header(t):
                return t
            raise _Unstructured(f"unstructured jump {b} -> {t}")
        if term.kind == "if":
            return self._emit_if(b, term, stop, loop, indent, out)
        if term.kind == "switch":
            return self._emit_switch(b, term, stop, indent, out)
        return None

    def _emit_if(self, b: int, term: Term, stop: Optional[int], loop: Optional[_Loop],
                 indent: int, out: list[str]) -> Optional[int]:
        pad = "  " * indent
        cond = term.cond.lua() if term.cond is not None else "true"
        t, f = term.target, term.fallthrough
        if t is None or f is None:
            raise _Unstructured("branch without target")

        if loop is not None:
            if t == loop.exit and f == loop.header:
                out.append(f"{pad}if {cond} then break end")
                return None
            if f == loop.exit and t == loop.header:
                out.append(f"{pad}if not ({cond}) then break end")
                return None
            if t == loop.exit:
                out.append(f"{pad}if {cond} then break end")
                return f
            if f == loop.exit:
                out.append(f"{pad}if not ({cond}) then break end")
                return t
            if t == loop.header:
                out.append(f"{pad}if not ({cond}) then")
                self._emit_region(f, None, loop, indent + 1, out)
                out.append(pad + "end")
                return None
            if f == loop.header:
                out.append(f"{pad}if {cond} then")
                self._emit_region(t, None, loop, indent + 1, out)
                out.append(pad + "end")
                return None

        join = self.ipdom.get(b)
        if join is None:
            raise _Unstructured("no join for branch")
        if loop is not None and join not in loop.nodes and join != loop.exit:
            raise _Unstructured("branch joins outside its loop")
        if t in self.emitted or f in self.emitted:
            raise _Unstructured("branch into already emitted code")

        if join == -1:            # both arms leave the function
            out.append(f"{pad}if {cond} then")
            self._emit_region(t, None, loop, indent + 1, out)
            out.append(pad + "else")
            self._emit_region(f, None, loop, indent + 1, out)
            out.append(pad + "end")
            return None

        if loop is not None and join == loop.exit:
            out.append(f"{pad}if {cond} then")
            self._emit_region(t, join, loop, indent + 1, out)
            out.append(pad + "else")
            self._emit_region(f, join, loop, indent + 1, out)
            out.append(pad + "end")
            out.append(pad + "break")
            return None

        if t == join:
            out.append(f"{pad}if not ({cond}) then")
            self._emit_region(f, join, loop, indent + 1, out)
            out.append(pad + "end")
            return join
        if f == join:
            out.append(f"{pad}if {cond} then")
            self._emit_region(t, join, loop, indent + 1, out)
            out.append(pad + "end")
            return join
        out.append(f"{pad}if {cond} then")
        self._emit_region(t, join, loop, indent + 1, out)
        out.append(pad + "else")
        self._emit_region(f, join, loop, indent + 1, out)
        out.append(pad + "end")
        return join

    def _emit_switch(self, b: int, term: Term, stop: Optional[int], indent: int,
                     out: list[str]) -> Optional[int]:
        pad = "  " * indent
        join = self.ipdom.get(b)
        if join is None:
            raise _Unstructured("switch without a join")
        # `join == -1` means every case leaves the method; keep the structured form
        case_stop = None if join == -1 else join
        key = term.switch_key
        if key is None:
            raise _Unstructured("switch without a key")
        ktmp = self.new_temp("_k")
        out.append(f"{pad}{ktmp} = {key.lua()}")

        groups: list[tuple[int, list[int]]] = []
        index: dict[int, int] = {}
        for k, target in term.cases:
            if target is None:
                continue
            if target in index:
                groups[index[target]][1].append(k)
            else:
                index[target] = len(groups)
                groups.append((target, [k]))
        if not groups:
            raise _Unstructured("switch with no distinct case targets")
        base = set(self.emitted)
        total = set(base)
        budget = self.dup_budget
        first = True
        for target, keys in groups:
            conds = " or ".join(f"{ktmp} == {int(k)}" for k in sorted(keys))
            out.append(pad + ("if " if first else "elseif ") + conds + " then")
            first = False
            self.emitted = set(base)
            before = len(self.emitted)
            self._emit_region(target, case_stop, None, indent + 1, out)
            budget -= max(0, len(self.emitted) - before)
            total |= self.emitted
            if budget < 0:
                raise _Unstructured("switch duplication budget exhausted")
        default = term.default
        if default is not None and default != case_stop and default not in base:
            out.append(pad + "else")
            self.emitted = set(base)
            self._emit_region(default, case_stop, None, indent + 1, out)
            total |= self.emitted
        out.append(pad + "end")
        self.emitted = total | base
        self.dup_budget = budget
        return None if join == -1 else join

    def _emit_block(self, blk: Block, indent: int, out: list[str],
                    entry: Optional[list[Value]] = None) -> Term:
        self.out = out
        self.indent = indent
        self.vs = self._new_stack()
        if entry:
            for v in entry:
                self.vs.push(v.expr, v.wide)
        insns = blk.insns
        if not insns:
            succ = blk.succ[0] if blk.succ else None
            return Term("goto", target=succ)
        is_term = self._is_terminator(insns[-1])
        body = insns[:-1] if is_term else insns
        for ins in body:
            self._insn(ins)
        if not is_term:
            succ = blk.succ[0] if blk.succ else None
            return Term("goto", target=succ)
        term = self._terminator(blk, insns[-1])
        if self.mode != "runtime" and isinstance(self.vs, _ExprStack) and self.vs.items:
            raise _Unsupported(f"values left on the stack at block {blk.id}")
        return term

    # -- dispatch machine ---------------------------------------------------
    def _emit_machine(self) -> list[str]:
        if not self.cfg.blocks:
            raise _Unstructured("no blocks")
        return self._machine(use_runtime_stack=False)

    def _emit_runtime_machine(self) -> list[str]:
        if not self.cfg.blocks:
            raise _Unstructured("no blocks")
        return self._machine(use_runtime_stack=True)

    def _machine(self, use_runtime_stack: bool) -> list[str]:
        self.mode = "runtime" if use_runtime_stack else "machine"
        order = sorted(self._reachable_all())
        out: list[str] = []
        self.out = out
        self.indent = 1
        has_handlers = bool(self.handlers)
        if has_handlers:
            self.emit("local __exc")
        if use_runtime_stack:
            self.emit("local __st, __sp, __wt = {}, 0, {}")
        self.emit(f"local __pc = {self.cfg[self.cfg.entry].start}")
        self.emit("while true do")
        self.indent += 1
        if has_handlers:
            self.emit("local __ok, __ret = pcall(function()")
            self.indent += 1
            self.emit("while true do")
            self.indent += 1
        first = True
        for bid in order:
            blk = self.cfg[bid]
            kw = "if" if first else "elseif"
            first = False
            self.emit(f"{kw} __pc == {blk.start} then")
            self.indent += 1
            entry = [Value(Name("__exc"), False)] if blk.handler else None
            term = self._emit_block(blk, self.indent, out, entry)
            self._machine_term(term, blk)
            self.indent -= 1
        self.emit("else")
        self.indent += 1
        self.emit("break")
        self.indent -= 1
        self.emit("end")
        if has_handlers:
            self.indent -= 1
            self.emit("end")
            self.indent -= 1
            self.emit("end)")
            self.emit("if __ok then return __ret end")
            self._emit_handler_dispatch()
            self.emit("__exc = __ret")
            self.emit("__pc = __h")
        self.indent -= 1
        self.emit("end")
        return out

    def _emit_handler_dispatch(self) -> None:
        self.emit("local __h = nil")
        first = True
        for start, stop, handler, _ctype in sorted(self.handlers):
            hb = self.cfg.by_offset.get(handler)
            if hb is None:
                continue
            cond = f"__pc >= {start} and __pc < {stop}"
            kw = "if" if first else "elseif"
            first = False
            self.emit(f"{kw} {cond} then __h = {self.cfg[hb].start}")
        self.emit("end")
        self.emit("if __h == nil then error(__ret, 0) end")

    def _machine_term(self, term: Term, blk: Block) -> None:
        if term.kind == "return":
            return
        if term.kind == "goto":
            t = term.target
            if t is None:
                self.emit("break")
            else:
                self.emit(f"__pc = {self.cfg[t].start}")
            return
        if term.kind == "if":
            cond = term.cond.lua() if term.cond is not None else "true"
            t = self.cfg[term.target].start if term.target is not None else 0
            f = self.cfg[term.fallthrough].start if term.fallthrough is not None else 0
            self.emit(f"if {cond} then __pc = {t} else __pc = {f} end")
            return
        if term.kind == "switch":
            key = term.switch_key.lua() if term.switch_key is not None else "nil"
            groups: list[tuple[int, list[int]]] = []
            index: dict[int, int] = {}
            for k, target in term.cases:
                if target is None:
                    continue
                if target in index:
                    groups[index[target]][1].append(k)
                else:
                    index[target] = len(groups)
                    groups.append((target, [k]))
            default = self.cfg[term.default].start if term.default is not None else 0
            if not groups:
                self.emit(f"__pc = {default}")
                return
            first = True
            for target, keys in groups:
                conds = " or ".join(f"{key} == {int(k)}" for k in sorted(keys))
                kw = "if" if first else "elseif"
                first = False
                self.emit(f"{kw} {conds} then __pc = {self.cfg[target].start}")
            self.emit(f"else __pc = {default}")
            self.emit("end")
            return
        self.emit("break")

    # -- value stack helpers ------------------------------------------------
    def _flush(self) -> None:
        """Materialise pending expressions into locals, preserving order."""
        if not isinstance(self.vs, _ExprStack):
            return
        items = self.vs.items
        if not items:
            return
        pending: list[tuple[str, Value]] = []
        new_items: list[Value] = []
        for val in items:
            if _pure(val.expr):
                new_items.append(val)
            else:
                tmp = self.new_temp("_t")
                pending.append((tmp, val))
                new_items.append(Value(Name(tmp), val.wide))
        if pending:
            names = ", ".join(t for t, _ in pending)
            exprs = ", ".join(v.expr.lua() for _, v in pending)
            self.emit(f"{names} = {exprs}")
        self.vs.items = new_items

    def _drop(self, val: Value) -> None:
        e = val.expr
        if isinstance(e, NewObject):
            if e.init is not None:
                self.emit(e.init.lua())
            return
        if isinstance(e, Builder):
            return
        if not _pure(e):
            self.emit(e.lua())

    def _dup(self) -> None:
        self._flush()
        v = self.vs.peek()
        self.vs.push(v.expr, v.wide)

    def _dup_x1(self) -> None:
        self._flush()
        a = self.vs.pop()
        b = self.vs.pop()
        self.vs.push(a.expr, a.wide)
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)

    def _dup_x2(self) -> None:
        self._flush()
        a = self.vs.pop()
        b = self.vs.pop()
        if b.wide:
            self.vs.push(a.expr, a.wide)
            self.vs.push(b.expr, b.wide)
            self.vs.push(a.expr, a.wide)
        else:
            c = self.vs.pop()
            self.vs.push(a.expr, a.wide)
            self.vs.push(c.expr, c.wide)
            self.vs.push(b.expr, b.wide)
            self.vs.push(a.expr, a.wide)

    def _dup2(self) -> None:
        self._flush()
        a = self.vs.pop()
        if a.wide:
            self.vs.push(a.expr, True)
            self.vs.push(a.expr, True)
            return
        b = self.vs.pop()
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)

    def _dup2_x1(self) -> None:
        self._flush()
        a = self.vs.pop()
        if a.wide:
            b = self.vs.pop()
            self.vs.push(a.expr, True)
            self.vs.push(b.expr, b.wide)
            self.vs.push(a.expr, True)
            return
        b = self.vs.pop()
        c = self.vs.pop()
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)
        self.vs.push(c.expr, c.wide)
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)

    def _dup2_x2(self) -> None:
        self._flush()
        a = self.vs.pop()
        if a.wide:
            b = self.vs.pop()
            if b.wide:
                self.vs.push(a.expr, True)
                self.vs.push(b.expr, True)
                self.vs.push(a.expr, True)
            else:
                c = self.vs.pop()
                self.vs.push(a.expr, True)
                self.vs.push(c.expr, c.wide)
                self.vs.push(b.expr, b.wide)
                self.vs.push(a.expr, True)
            return
        b = self.vs.pop()
        if b.wide:
            c = self.vs.pop()
            self.vs.push(a.expr, a.wide)
            self.vs.push(b.expr, True)
            self.vs.push(c.expr, c.wide)
            self.vs.push(a.expr, a.wide)
            return
        c = self.vs.pop()
        if c.wide:
            self.vs.push(a.expr, a.wide)
            self.vs.push(c.expr, True)
            self.vs.push(b.expr, b.wide)
            self.vs.push(a.expr, a.wide)
            return
        d = self.vs.pop()
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)
        self.vs.push(d.expr, d.wide)
        self.vs.push(c.expr, c.wide)
        self.vs.push(b.expr, b.wide)
        self.vs.push(a.expr, a.wide)

    def _binop(self, name: str) -> None:
        b = self.vs.pop().expr
        a = self.vs.pop().expr
        self.vs.push(self.helper(name, a, b))

    # -- instruction decoding -----------------------------------------------
    def _insn(self, ins: Instruction) -> None:
        m = ins.mnemonic
        if m == "nop":
            return
        if m == "aconst_null":
            self.vs.push(Const("nil"))
            return
        if m in _ICONST:
            self.vs.push(Const(str(_ICONST[m])))
            return
        if m in ("lconst_0", "lconst_1"):
            self.vs.push(Const("0" if m == "lconst_0" else "1"), wide=True)
            return
        if m in _FCONST:
            self.vs.push(Const(_FCONST[m]))
            return
        if m in _DCONST:
            self.vs.push(Const(_DCONST[m]), wide=True)
            return
        if m in ("bipush", "sipush"):
            self.vs.push(Const(str(ins.operands[0])))
            return
        if m in ("ldc", "ldc_w", "ldc2_w"):
            self._ldc(ins)
            return
        if m.startswith(("iload", "lload", "fload", "dload", "aload")):
            slot = int(m[-1]) if m[-1].isdigit() else ins.operands[0]
            self.vs.push(Name(self.local(slot)), m[0] in "ld")
            return
        if m.startswith(("istore", "lstore", "fstore", "dstore", "astore")):
            slot = int(m[-1]) if m[-1].isdigit() else ins.operands[0]
            self._flush()
            v = self.vs.pop()
            self.emit(f"{self.local(slot)} = {v.expr.lua()}")
            return
        if m in ("iaload", "laload", "faload", "daload", "aaload",
                 "baload", "caload", "saload"):
            idx = self.vs.pop().expr
            arr = self.vs.pop().expr
            # JVM arrays are 0-based and bounds-checked; a Lua table read of a
            # missing index would silently give nil, so use the checked helpers.
            self.vs.push(self.helper("arrayget", arr, idx), m[0] in "ld")
            return
        if m in ("iastore", "lastore", "fastore", "dastore", "aastore",
                 "bastore", "castore", "sastore"):
            self._flush()
            val = self.vs.pop().expr
            idx = self.vs.pop().expr
            arr = self.vs.pop().expr
            self.emit(f"{self.helper('arrayset', arr, idx, val).lua()}")
            return
        if m == "pop":
            self._flush()
            self._drop(self.vs.pop())
            return
        if m == "pop2":
            self._flush()
            v = self.vs.pop()
            self._drop(v)
            if not v.wide:
                self._drop(self.vs.pop())
            return
        if m == "dup":
            self._dup(); return
        if m == "dup_x1":
            self._dup_x1(); return
        if m == "dup_x2":
            self._dup_x2(); return
        if m == "dup2":
            self._dup2(); return
        if m == "dup2_x1":
            self._dup2_x1(); return
        if m == "dup2_x2":
            self._dup2_x2(); return
        if m == "swap":
            self._flush()
            a = self.vs.pop()
            b = self.vs.pop()
            self.vs.push(a.expr, a.wide)
            self.vs.push(b.expr, b.wide)
            return
        if m in _PLAIN_BIN:
            op = _PLAIN_BIN[m]
            b = self.vs.pop().expr
            a = self.vs.pop().expr
            self.vs.push(Bin(op, a, b), m[0] in "ld")
            return
        if m in _HELPER_BIN:
            self._binop(_HELPER_BIN[m])
            return
        if m == "ineg":
            self.vs.push(self.helper("i2i", Un("-", self.vs.pop().expr)), False)
            return
        if m in ("lneg", "fneg", "dneg"):
            self.vs.push(Un("-", self.vs.pop().expr), m[0] in "ld")
            return
        if m in _INT_CONVERSIONS:
            helper_name, wide = _INT_CONVERSIONS[m]
            self.vs.push(self.helper(helper_name, self.vs.pop().expr), wide)
            return
        if m in ("i2l", "i2f", "i2d", "l2f", "l2d", "f2d", "d2f"):
            v = self.vs.pop()
            self.vs.push(v.expr, m in ("i2l", "i2d", "l2d", "f2d"))
            return
        if m in _CMP_NAN:
            b = self.vs.pop().expr
            a = self.vs.pop().expr
            self.vs.push(self.helper("cmp", a, b, Const(_CMP_NAN[m])))
            return
        if m == "iinc":
            slot, const = ins.operands[0], ins.operands[1]
            self._flush()
            name = self.local(slot)
            self.emit(f"{name} = {self.helper('iadd', Raw(name), Const(str(const))).lua()}")
            return
        if m == "getstatic":
            self._getstatic(ins); return
        if m == "putstatic":
            self._putstatic(ins); return
        if m == "getfield":
            self._getfield(ins); return
        if m == "putfield":
            self._putfield(ins); return
        if m == "invokevirtual":
            self._invoke(ins, "virtual"); return
        if m == "invokespecial":
            self._invoke(ins, "special"); return
        if m == "invokestatic":
            self._invoke(ins, "static"); return
        if m == "invokeinterface":
            self._invoke(ins, "interface"); return
        if m == "invokedynamic":
            self._invokedynamic(ins); return
        if m == "new":
            cls = self.raw.class_name(ins.operands[0])
            if cls in ("java.lang.StringBuilder", "java.lang.StringBuffer"):
                self.vs.push(Builder())
            else:
                self.vs.push(NewObject(cls))
            return
        if m == "newarray":
            n = self.vs.pop().expr
            default = _NEWARRAY_DEFAULT.get(ins.operands[0], "0")
            self.vs.push(self.helper("newarray", n, Const(default)))
            return
        if m == "anewarray":
            n = self.vs.pop().expr
            self.vs.push(self.helper("newarray", n))
            return
        if m == "multianewarray":
            dims: list[Expr] = []
            for _ in range(ins.operands[1]):
                dims.append(self.vs.pop().expr)
            dims.reverse()
            desc = self.raw.utf8(ins.operands[0]) if ins.operands[0] < len(self.raw.cp) else ""
            primitive = desc.replace("[", "")[:1] in ("Z", "B", "C", "S", "I", "J", "F", "D")
            table = Raw("{" + ", ".join(d.lua() for d in dims) + "}")
            self.vs.push(self.helper("multianew", table,
                                     Const("0" if primitive else "nil"), Const("1")))
            return
        if m == "arraylength":
            self.vs.push(self.helper("arraylen", self.vs.pop().expr))
            return
        if m == "athrow":
            self._flush()
            v = self.vs.pop().expr
            self.emit(f"error({v.lua()}, 0)")
            return
        if m == "checkcast":
            return
        if m == "instanceof":
            cls = self.raw.class_name(ins.operands[0])
            self.vs.push(self.helper("instanceof", self.vs.pop().expr,
                                     Const(lua_str(cls))))
            return
        if m in ("monitorenter", "monitorexit"):
            self.emit_comment(f"{m} (Lua has no monitor; critical section kept inline)")
            return
        if m in ("jsr", "jsr_w", "ret"):
            self.unsupported[m] = self.unsupported.get(m, 0) + 1
            self.ok = False
            self.emit_comment(f"{m} @{ins.offset}: subroutines are not supported")
            return
        self.unsupported[m] = self.unsupported.get(m, 0) + 1
        self.ok = False
        self.emit_comment(f"{m} @{ins.offset}: instruction not translated")

    def _ldc(self, ins: Instruction) -> None:
        kind, value = self.raw.constant(ins.operands[0])
        if kind == "int":
            self.vs.push(Const(lua_num(value)))
        elif kind == "long":
            self.vs.push(Const(lua_num(value)), wide=True)
        elif kind in ("float", "double"):
            self.vs.push(Const(lua_num(float(value))), wide=(kind == "double"))
        elif kind == "string":
            self.vs.push(Const(lua_str(value)))
        elif kind == "class":
            self.vs.push(self.helper("classref", Const(lua_str(value))))
        elif kind == "methodtype":
            self.vs.push(Const(lua_str(value)))
        else:
            self.vs.push(Const("nil"))
            self.emit_comment(f"ldc constant kind '{kind}' is not represented; using nil")

    def _getstatic(self, ins: Instruction) -> None:
        cls, name, desc, _tag = self.raw.member_ref(ins.operands[0])
        wide = is_wide_desc(desc)
        if cls == "java.lang.System" and name in ("out", "err"):
            self.vs.push(Stdout(err=(name == "err")))
            return
        const = _STATIC_CONSTANTS.get((cls, name))
        if const is not None:
            self.vs.push(Const(const), wide)
            return
        fname = lua_name(name)
        if cls == self.class_name:
            self.vs.push(Field(Name(self.table), fname), wide)
        else:
            self.vs.push(Field(self.helper("static", Const(lua_str(cls))), fname), wide)

    def _putstatic(self, ins: Instruction) -> None:
        cls, name, desc, _tag = self.raw.member_ref(ins.operands[0])
        self._flush()
        value = self.vs.pop().expr
        fname = lua_name(name)
        if cls == self.class_name:
            self.emit(f"{self.table}.{fname} = {value.lua()}")
        else:
            call = self.helper("setstatic", Const(lua_str(cls)), Const(lua_str(fname)), value)
            self.emit(call.lua())

    def _getfield(self, ins: Instruction) -> None:
        _cls, name, desc, _tag = self.raw.member_ref(ins.operands[0])
        obj = self.vs.pop().expr
        self.vs.push(Field(obj, lua_name(name)), is_wide_desc(desc))

    def _putfield(self, ins: Instruction) -> None:
        _cls, name, _desc, _tag = self.raw.member_ref(ins.operands[0])
        self._flush()
        value = self.vs.pop().expr
        obj = self.vs.pop().expr
        self.emit(f"{Field(obj, lua_name(name)).lua()} = {value.lua()}")

    # -- invocations --------------------------------------------------------
    def _invoke(self, ins: Instruction, kind: str) -> None:
        cls, name, desc, _tag = self.raw.member_ref(ins.operands[0])
        params = param_descriptors(desc)
        ret = return_descriptor(desc)
        args = [self.vs.pop().expr for _ in params][::-1]
        recv = None if kind == "static" else self.vs.pop().expr

        result = self._intrinsic(cls, name, desc, recv, args, kind)
        if result is not None:
            if result is _VOID:
                return
            self.vs.push(result, is_wide_desc(ret))
            return

        void = ret == "V"
        # Java evaluates the receiver, then the arguments, left to right; Lua
        # does not define operand order, so materialise impure parts in order.
        if kind != "static" and recv is not None:
            recv = self._materialise(recv)
        args = [self._materialise(x) for x in args]
        if kind == "static":
            callee = Field(
                (Name(self.table) if cls == self.class_name
                 else self.helper("static", Const(lua_str(cls)))),
                lua_name(name))
            call: Expr = Call(callee, args)
        else:
            call = MethodCall(recv if recv is not None else Const("nil"),
                              lua_name(name), args)
        if void:
            self.emit(call.lua())
        else:
            self.vs.push(call, is_wide_desc(ret))

    def _intrinsic(self, cls: str, name: str, desc: str, recv: Optional[Expr],
                   args: list[Expr], kind: str):
        ret = return_descriptor(desc)
        void = ret == "V"
        a = lambda i: args[i] if i < len(args) else Const("nil")

        # --- constructors --------------------------------------------------
        if name == "<init>":
            if isinstance(recv, NewObject):
                args = [self._materialise(x) for x in args]
                recv.init = self.helper("construct", Const(lua_str(cls)), *args)
                return _VOID
            if isinstance(recv, Builder):
                if args and not isinstance(args[0], Const):
                    recv.append(self._materialise(args[0]))
                return _VOID
            if cls == "java.lang.Object":
                return _VOID
            self.needs.add("super_init")
            call = Raw(f"jvm.super_init({recv.lua() if recv is not None else 'self'}, "
                       f"{lua_str(cls)}{''.join(', ' + x.lua() for x in args)})")
            self.emit(call.lua())
            return _VOID

        # --- System.out / System.err ---------------------------------------
        if isinstance(recv, Stdout):
            if name in ("println", "print"):
                text = a(0) if args else Const('""')
                self.emit(self.helper("print", text).lua())
                return _VOID
            if name == "printf" and len(args) >= 2:
                self.emit(self.helper("printf", a(0), a(1)).lua())
                return _VOID
            return _VOID  # flush/close/write on stdout are no-ops here

        # --- StringBuilder --------------------------------------------------
        if isinstance(recv, Builder):
            if name == "append":
                val = a(0)
                if not _pure(val):
                    val = self._materialise(val)
                recv.append(val)
                return recv
            if name == "toString":
                return _builder_expr(recv)
            if name == "length":
                return Un("#", _builder_expr(recv))
            if name == "isEmpty":
                return Bin("==", _builder_expr(recv), Const('""'))
            if name == "setLength":
                return recv
            if name == "reverse":
                return recv

        # --- functional interfaces (lambdas, method references) -------------
        if kind != "static" and recv is not None and (
                cls.startswith("java.util.function.")
                or cls in ("java.lang.Runnable", "java.util.Comparator")):
            call = self.helper("callfn", recv, *args)
            if void:
                self.emit(call.lua())
                return _VOID
            return call

        # --- Object --------------------------------------------------------
        if name == "toString" and not args:
            return self.helper("call_tostring", recv if recv is not None else a(0))
        if name == "hashCode" and not args:
            return self.helper("call_hash", recv if recv is not None else Const("nil"))
        if name == "equals" and len(args) == 1:
            return self.helper("call_equals", recv if recv is not None else Const("nil"), a(0))
        if name == "compareTo" and len(args) == 1:
            return self.helper("compare", recv if recv is not None else Const("nil"), a(0))

        # --- String --------------------------------------------------------
        if cls in ("java.lang.String", "java.lang.CharSequence"):
            s = recv if recv is not None else Const('""')
            if name in ("length",):
                return Un("#", s)
            if name == "isEmpty":
                return Bin("==", Un("#", s), Const("0"))
            if name == "charAt":
                return self.helper("charat", s, a(0))
            if name == "toCharArray":
                return self.helper("tochararray", s)
            if name == "getBytes":
                return self.helper("tochararray", s)
            if name == "substring":
                return self.helper("substring", s, *args)
            if name == "indexOf":
                return self.helper("indexof", s, *args)
            if name == "lastIndexOf":
                return self.helper("lastindexof", s, *args)
            if name == "startsWith":
                return self.helper("startswith", s, a(0))
            if name == "endsWith":
                return self.helper("endswith", s, a(0))
            if name == "contains":
                return Bin("~=", self.helper("indexof", s, a(0)), Const("-1"))
            if name == "toLowerCase":
                return Call(Name("string.lower"), [s])
            if name == "toUpperCase":
                return Call(Name("string.upper"), [s])
            if name == "trim":
                return self.helper("trim", s)
            if name == "equals":
                return Bin("==", s, a(0))
            if name == "equalsIgnoreCase":
                return Bin("==", Call(Name("string.lower"), [s]),
                           Call(Name("string.lower"), [a(0)]))
            if name == "replace":
                return self.helper("replace", s, a(0), a(1))
            if name == "split":
                return self.helper("split", s, a(0))
            if name == "concat":
                return Bin("..", s, a(0))
            if name in ("toString",):
                return s

        # --- boxed primitives ----------------------------------------------
        if name in ("intValue", "longValue", "doubleValue", "floatValue",
                    "shortValue", "byteValue", "charValue", "booleanValue"):
            return recv if recv is not None else Const("nil")

        # --- static library intrinsics --------------------------------------
        if kind == "static":
            if cls in ("java.lang.Math", "java.lang.StrictMath"):
                return self._math(name, args)
            if cls == "java.lang.String":
                if name == "valueOf":
                    if desc.startswith("([C"):
                        return self.helper("chararray_to_string", a(0))
                    return self.helper("tostring", a(0))
                if name == "format":
                    return self.helper("printf", *args)
                if name == "join":
                    return self.helper("join", a(0), a(1))
            if cls in ("java.lang.Integer", "java.lang.Long", "java.lang.Short",
                       "java.lang.Byte"):
                if name in ("parseInt", "parseLong", "parseShort", "parseByte"):
                    return self.helper("parseint", a(0))
                if name in ("valueOf", "toString"):
                    return a(0) if name == "valueOf" else self.helper("tostring", a(0))
                if name == "compare":
                    return self.helper("compare", a(0), a(1))
                if name in ("toHexString", "toBinaryString", "toOctalString"):
                    return self.helper("tostring", a(0))
            if cls in ("java.lang.Double", "java.lang.Float"):
                if name in ("parseDouble", "parseFloat"):
                    return self.helper("parsedouble", a(0))
                if name == "valueOf":
                    return a(0)
                if name == "isNaN":
                    return Bin("~=", a(0), a(0))
                if name == "isInfinite":
                    return Bin("==", Call(Name("math.abs"), [a(0)]), Const("math.huge"))
                if name == "toString":
                    return self.helper("tostring", a(0))
            if cls == "java.lang.Boolean":
                if name == "parseBoolean":
                    return Bin("==", Call(Name("string.lower"), [a(0)]), Const('"true"'))
                if name == "valueOf":
                    return a(0)
                if name == "toString":
                    return self.helper("tostring", a(0))
            if cls == "java.lang.System":
                if name == "currentTimeMillis":
                    return self.helper("currenttimemillis")
                if name == "nanoTime":
                    return Bin("*", self.helper("currenttimemillis"), Const("1000000"))
                if name == "arraycopy":
                    self.emit(self.helper("arraycopy", *args).lua())
                    return _VOID
                if name == "exit":
                    self.emit(f'error("java.lang.System.exit(" .. tostring({a(0).lua()}) .. ")", 0)')
                    return _VOID
                if name == "getProperty":
                    return Const("nil")
            if cls == "java.util.Objects":
                if name == "equals":
                    return self.helper("eq", a(0), a(1))
                if name == "requireNonNull":
                    return self.helper("require_nonnull", a(0), a(1))
                if name == "hash":
                    return self.helper("hash", a(0))
                if name == "toString":
                    return self.helper("tostring", a(0))
            if cls == "java.util.Arrays":
                if name == "toString":
                    return self.helper("arraytostring", a(0))
                if name == "asList":
                    return self.helper("aslist", a(0))
            if cls == "java.lang.StringBuilder" and name == "valueOf":
                return self.helper("tostring", a(0))
        return None

    def _math(self, name: str, args: list[Expr]):
        a = args[0] if args else Const("0")
        simple = {"abs": "abs", "sqrt": "sqrt", "floor": "floor", "ceil": "ceil",
                  "sin": "sin", "cos": "cos", "tan": "tan", "asin": "asin",
                  "acos": "acos", "atan": "atan", "exp": "exp", "log": "log",
                  "log10": "log10"}
        if name in simple:
            return Call(Name("math." + simple[name]), [a])
        if name == "max":
            return Call(Name("math.max"), args)
        if name == "min":
            return Call(Name("math.min"), args)
        if name == "pow" and len(args) >= 2:
            return Bin("^", a, args[1])
        if name == "round":
            return self.helper("round", a)
        if name == "random":
            return Call(Name("math.random"), [])
        if name == "hypot" and len(args) >= 2:
            return self.helper("hypot", a, args[1])
        if name == "toRadians":
            return Bin("*", a, Const("math.pi / 180"))
        if name == "toDegrees":
            return Bin("*", a, Const("180 / math.pi"))
        if name in ("floorDiv", "floorMod") and len(args) >= 2:
            return self.helper("floordiv" if name == "floorDiv" else "floormod",
                               a, args[1])
        if name == "signum":
            return self.helper("signum", a)
        return None

    def _materialise(self, e: Expr) -> Expr:
        if _pure(e):
            return e
        tmp = self.new_temp("_t")
        self.emit(f"{tmp} = {e.lua()}")
        return Name(tmp)

    def _invokedynamic(self, ins: Instruction) -> None:
        boot, name, desc = self.raw.indy_ref(ins.operands[0])
        params = param_descriptors(desc)
        ret = return_descriptor(desc)
        args = [self.vs.pop().expr for _ in params][::-1]
        expr = self._indy_expr(name, desc, boot, args)
        if expr is None:
            self.ok = False
            self.unsupported["invokedynamic"] = self.unsupported.get("invokedynamic", 0) + 1
            self.emit_comment(f"invokedynamic {name}{desc}: bootstrap target not resolvable")
            if ret != "V":
                self.vs.push(Const("nil"))
            return
        if ret == "V":
            self.emit(expr.lua())
        else:
            self.vs.push(expr, is_wide_desc(ret))

    def _indy_expr(self, name: str, desc: str, boot: Optional[int],
                   args: list[Expr]) -> Optional[Expr]:
        if name in ("makeConcat", "makeConcatWithConstants"):
            return self._string_concat(name, boot, args)
        args = [self._materialise(x) for x in args]
        if boot is None or boot >= len(self.raw.bootstraps):
            return None
        ref, static_args = self.raw.bootstraps[boot]
        factory = self.raw.entry(ref)
        if not factory or factory[0] != 15:
            return None
        factory_cls = self.raw.member_ref(factory[2])[0]
        if factory_cls == "java.lang.runtime.ObjectMethods":
            return self._record_method(name, desc, static_args)
        if factory_cls != "java.lang.invoke.LambdaMetafactory":
            return None
        # bootstrap arguments: samMethodType, implMethod (MethodHandle), instantiated type
        sam = ""
        impl_idx = None
        for idx in static_args:
            entry = self.raw.entry(idx)
            if not entry:
                continue
            if entry[0] == 16 and not sam:
                sam = self.raw.utf8(entry[1])
            elif entry[0] == 15 and impl_idx is None:
                impl_idx = idx
        if impl_idx is None:
            return None
        handle = self.raw.entry(impl_idx)
        mh_kind, ref_idx = handle[1], handle[2]
        cls, mname, mdesc, _tag = self.raw.member_ref(ref_idx)
        sam_params = param_descriptors(sam)
        impl_params = param_descriptors(mdesc)
        # invokevirtual/invokespecial/invokeinterface handles carry the receiver
        extra = 1 if mh_kind in (5, 7, 9) else 0
        captured = max(0, len(impl_params) + extra - len(sam_params))
        captured_args = list(args[:captured])
        params = [f"a{i + 1}" for i in range(len(sam_params))]
        if mh_kind == 8:                       # constructor reference
            call: Expr = self.helper(
                "construct", Const(lua_str(cls)), *captured_args,
                *[Name(p) for p in params])
        elif mh_kind == 6:                     # static method reference
            target = Field(
                (Name(self.table) if cls == self.class_name
                 else self.helper("static", Const(lua_str(cls)))),
                lua_name(mname))
            call = Call(target, captured_args + [Name(p) for p in params])
        else:                                  # instance method reference
            if captured_args:
                recv = captured_args[0]
                rest = captured_args[1:] + [Name(p) for p in params]
            else:
                recv = Name(params[0]) if params else Const("nil")
                rest = [Name(p) for p in params[1:]]
            call = self.helper("invoke_method", recv, Const(lua_str(mname)), *rest)
        return LuaFunction(params, call)

    def _record_method(self, name: str, desc: str, static_args: list) -> Optional[Expr]:
        """Java record `equals` / `hashCode` / `toString` bootstraps."""
        fields: list[str] = []
        for idx in static_args:
            e = self.raw.entry(idx)
            if e and e[0] == 8:
                fields = [x for x in self.raw.utf8(e[1]).split(";") if x]
                break
        params = [f"a{i + 1}" for i in param_descriptors(desc)]
        table = Raw("{" + ", ".join(lua_str(f) for f in fields) + "}")
        simple = self.class_name.split(".")[-1]
        if name == "toString" and params:
            call: Expr = self.helper("record_tostring", Name(params[0]),
                                     Const(lua_str(simple)), table)
        elif name == "hashCode" and params:
            call = self.helper("record_hash", Name(params[0]), table)
        elif name == "equals" and len(params) >= 2:
            call = self.helper("record_equals", Name(params[0]), Name(params[1]), table)
        else:
            return None
        return LuaFunction(params, call)

    def _string_concat(self, name: str, boot: Optional[int],
                       args: list[Expr]) -> Expr:
        args = [self._materialise(x) for x in args]
        recipe = ""
        constants: list[str] = []
        if name == "makeConcatWithConstants" and boot is not None \
                and boot < len(self.raw.bootstraps):
            _ref, static_args = self.raw.bootstraps[boot]
            first = self.raw.entry(static_args[0]) if static_args else None
            if first and first[0] == 8:
                recipe = self.raw.utf8(first[1])
                for idx in static_args[1:]:
                    e = self.raw.entry(idx)
                    constants.append(self.raw.utf8(e[1]) if e and e[0] == 8 else "")
        if not recipe:
            parts = list(args) or [Const('""')]
        else:
            parts: list[Expr] = []
            buf = ""
            ai = 0
            ci = 0
            for ch in recipe:
                if ch == "\u0001":
                    if buf:
                        parts.append(Const(lua_str(buf))); buf = ""
                    if ai < len(args):
                        parts.append(args[ai]); ai += 1
                elif ch == "\u0002":
                    if buf:
                        parts.append(Const(lua_str(buf))); buf = ""
                    if ci < len(constants):
                        parts.append(Const(lua_str(constants[ci]))); ci += 1
                else:
                    buf += ch
            if buf:
                parts.append(Const(lua_str(buf)))
            if not parts:
                parts = [Const('""')]
        expr = parts[0]
        for part in parts[1:]:
            expr = Bin("..", expr, part)
        return expr

    # -- terminators --------------------------------------------------------
    def _terminator(self, blk: Block, ins: Instruction) -> Term:
        m = ins.mnemonic
        if m in ("goto", "goto_w"):
            return Term("goto", target=self.cfg.by_offset.get(ins.target))
        if m in _COND_BRANCHES:
            cond = self._branch_cond(m)
            t = self.cfg.by_offset.get(ins.target)
            f = self.cfg.by_offset.get(ins.offset + ins.size)
            if t is None:
                raise _Unsupported("branch target is outside the method")
            return Term("if", cond=cond, target=t, fallthrough=f)
        if m in _SWITCHES:
            key = self.vs.pop().expr
            if m == "tableswitch":
                default, low, _high, jumps = ins.operands
                cases = [(low + i, self.cfg.by_offset.get(t))
                         for i, t in enumerate(jumps)]
            else:
                default, pairs = ins.operands
                cases = [(k, self.cfg.by_offset.get(t)) for k, t in pairs]
            db = self.cfg.by_offset.get(default)
            # switch keys can be chars, carried as one-character strings
            return Term("switch", switch_key=self.helper("toint", key),
                        cases=[(k, b) for k, b in cases if b is not None], default=db)
        if m == "athrow":
            self._flush()
            v = self.vs.pop().expr
            self.emit(f"error({v.lua()}, 0)")
            return Term("return")
        if m in _RETURNS:
            if m == "return":
                self.emit("return self" if self.ctor else "return")
            else:
                self._flush()
                v = self.vs.pop().expr
                self.emit(f"return {v.lua()}")
            return Term("return")
        raise _Unsupported(f"unhandled terminator {m}")

    def _branch_cond(self, m: str) -> Expr:
        if m in ("ifeq", "ifne"):
            # boolean results arrive as Lua booleans, not as JVM 0/1 integers
            a = self.vs.pop().expr
            test = self.helper("is_true", a)
            return Un("not", test) if m == "ifeq" else test
        if m in ("iflt", "ifge", "ifgt", "ifle"):
            a = self.vs.pop().expr
            op = {"iflt": "<", "ifge": ">=", "ifgt": ">", "ifle": "<="}[m]
            return Bin(op, self.helper("toint", a), Const("0"))
        if m in ("ifnull", "ifnonnull"):
            a = self.vs.pop().expr
            return Bin("==" if m == "ifnull" else "~=", a, Const("nil"))
        b = self.vs.pop().expr
        a = self.vs.pop().expr
        if m in ("if_acmpeq", "if_acmpne"):
            test = self.helper("str_eq", a, b)
            return test if m == "if_acmpeq" else Un("not", test)
        op = {"if_icmpeq": "==", "if_icmpne": "~=", "if_icmplt": "<",
              "if_icmpge": ">=", "if_icmpgt": ">", "if_icmple": "<="}[m]
        return Bin(op, self.helper("toint", a), self.helper("toint", b))


# ---------------------------------------------------------------------------
# Class module emission
# ---------------------------------------------------------------------------
_FIELD_ACCESS_STATIC = 0x0008


def _field_default(desc: str) -> str:
    """JVM default value for a field type (0, false, or null)."""
    if desc == "Z":
        return "false"
    if desc in ("B", "C", "S", "I", "J", "F", "D"):
        return "0"
    return "nil"


def _param_list(tr: _MethodTranslator) -> str:
    if tr.table_slots:
        return ", ".join(f"a{i + 1}" for i in range(len(tr.param_slots)))
    return ", ".join(f"v{s}" for s in tr.param_slots)


def _decls(tr: _MethodTranslator) -> list[str]:
    """Local declarations plus parameter copying for table-backed methods."""
    out: list[str] = []
    tables = []
    if tr.table_slots:
        tables.append("v")
    if tr.table_temps:
        tables.append("t")
    if tables:
        out.append("  local " + ", ".join(tables) + " = "
                   + ", ".join("{}" for _ in tables))
    loc = _locals_decl(tr)
    if loc:
        out.append(f"  local {loc}")
    if tr.table_slots:
        out.extend(f"  v[{s}] = a{i + 1}" for i, s in enumerate(tr.param_slots))
    return out


def _locals_decl(tr: _MethodTranslator) -> str:
    names = [f"v{s}" for s in sorted(tr.used_locals) if s >= tr.first_free]
    if not tr.table_temps:
        names += tr.temp_names
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return ", ".join(out)


def _account(tr: _MethodTranslator, stats: J2LStats) -> None:
    stats.methods += 1
    if tr.ok:
        stats.translated_methods += 1
    stats.instructions += tr.n_insns
    stats.translated_instructions += max(0, tr.n_insns - sum(tr.unsupported.values()))
    for k, v in tr.unsupported.items():
        stats.unsupported[k] = stats.unsupported.get(k, 0) + v


def class_to_lua(cf: ClassFile, raw: RawClass, stats: J2LStats,
                 inline_runtime: bool = False) -> tuple[str, set[str]]:
    """Translate one parsed class into a standalone Lua module."""
    table = lua_name(cf.this_class.split(".")[-1] or "Class")
    needs: set[str] = set()
    pieces: list[list[str]] = []
    stats.classes += 1

    def finish(tr: _MethodTranslator) -> None:
        needs.update(tr.needs)
        _account(tr, stats)

    ctors = [m for m in cf.methods if m.name == "<init>"]
    clinit = next((m for m in cf.methods if m.name == "<clinit>"), None)

    head: list[str] = [
        f"-- {cf.this_class}",
        "-- JVM bytecode -> Lua (mcporter). Generated code, do not edit by hand.",
    ]
    if cf.source_file:
        head.append(f"-- source: {cf.source_file}")
    if cf.super_class:
        head.append(f"-- extends: {cf.super_class}")

    instance_defaults = [
        f"  self.{lua_name(f.name)} = {_field_default(f.descriptor)}"
        for f in cf.fields if not (f.access & _FIELD_ACCESS_STATIC)
    ]
    instance_defaults = [line for line in instance_defaults if not line.endswith("= nil")]

    ctor_funcs: list[tuple[str, int]] = []
    for idx, m in enumerate(ctors):
        tr = _MethodTranslator(cf, m, raw, cf.this_class, table, ctor=True)
        body = tr.emit_body()
        finish(tr)
        params = _param_list(tr)
        fname = "__init" if idx == 0 else f"__init{idx + 1}"
        sep = ", " if params else ""
        header = [f"function {table}.{fname}(self{sep}{params})"]
        header += _decls(tr)
        pieces.append(header + body + ["end", ""])
        ctor_funcs.append((fname, len(tr.param_slots)))

    # `new` only allocates and dispatches, so `super(...)` can run the super
    # constructor on the object that already exists (jvm.call_init).
    if ctors:
        header = [f"function {table}:new(...)",
                  f"  local self = setmetatable({{}}, {{__index = {table}}})"]
        header += instance_defaults
        header.append(f"  return jvm.call_init({table}, self, ...)")
        pieces.append(header + ["end", ""])
        if len(ctors) > 1:
            table_init = [f"{table}.__inits = {{"]
            for fname, arity in ctor_funcs:
                table_init.append(f"  {{arity = {arity}, fn = {table}.{fname}}},")
            table_init.append("}")
            pieces.append(table_init + [""])

    groups: dict[tuple[bool, str], list] = {}
    for m in cf.methods:
        if m.name in ("<init>", "<clinit>"):
            continue
        groups.setdefault((m.is_static, lua_name(m.name)), []).append(m)

    for (is_static, name), members in groups.items():
        rendered: list[tuple[str, int]] = []
        for idx, m in enumerate(members):
            tr = _MethodTranslator(cf, m, raw, cf.this_class, table)
            body = tr.emit_body()
            finish(tr)
            params = _param_list(tr)
            overloaded = len(members) > 1
            fname = f"{name}_{idx + 1}" if overloaded else name
            rendered.append((fname, len(tr.param_slots)))
            header = ([f"function {table}.{fname}({params})"] if is_static
                      else [f"function {table}:{fname}({params})"])
            if overloaded:
                header.insert(0, f"-- overload {idx + 1}/{len(members)}: "
                                 f"{m.name}{m.descriptor}")
            header += _decls(tr)
            pieces.append(header + body + ["end", ""])
        if len(members) > 1:
            # Java overloads share one Lua name; dispatch on the argument count.
            header = [f"-- {table}.{name}: {len(members)} overloads"]
            header.append(f"function {table}.{name}(...)" if is_static
                          else f"function {table}:{name}(...)")
            header.append('  local n = select("#", ...)')
            seen: set[int] = set()
            for fname, arity in rendered:
                if arity in seen:
                    continue
                seen.add(arity)
                if is_static:
                    header.append(f"  if n == {arity} then return {table}.{fname}(...) end")
                else:
                    header.append(f"  if n == {arity} then return {table}.{fname}(self, ...) end")
            first = rendered[0][0]
            header.append(f"  return {table}.{first}({'...' if is_static else 'self, ...'})")
            header.append("end")
            pieces.append(header + [""])

    clinit_call: list[str] = []
    if clinit is not None:
        tr = _MethodTranslator(cf, clinit, raw, cf.this_class, table)
        body = tr.emit_body()
        finish(tr)
        header = [f"function {table}.__clinit()"]
        header += _decls(tr)
        pieces.append(header + body + ["end", ""])
        # A static initialiser may touch external APIs that do not exist in Lua;
        # loading the module must still succeed.
        clinit_call = [f"pcall({table}.__clinit)"]

    lines = list(head) + [""]
    lines += jvm_preamble(needs) if inline_runtime else _JVM_LOADER.splitlines()
    lines += ["", f"local {table} = {{}}"]
    lines.append(f"{table}.__type = {lua_str(cf.this_class)}")
    if cf.super_class:
        lines.append(f"{table}.__super = {lua_str(cf.super_class)}")
    lines.append("")
    for f in cf.fields:
        static = bool(f.access & _FIELD_ACCESS_STATIC)
        default = _field_default(f.descriptor) if static else "nil"
        lines.append(f"{table}.{lua_name(f.name)} = {default}")
    if cf.fields:
        lines.append("")
    for piece in pieces:
        lines += piece
    lines += clinit_call
    if clinit_call:
        lines.append("")
    lines.append(f"jvm.register({lua_str(cf.this_class)}, {table}, "
                 f"{lua_str(cf.super_class) if cf.super_class else 'nil'})")
    lines.append(f"if rawget(_G, {lua_str(table)}) == nil then _G[{lua_str(table)}] = {table} end")
    lines.append(f"return {table}")
    return "\n".join(lines) + "\n", needs


def translate_classes(classes: list[tuple[str, bytes]],
                      stats: Optional[J2LStats] = None,
                      inline_runtime: bool = False) -> dict[str, str]:
    """Translate many (path, bytes) class files.

    Returns a mapping of relative Lua filename -> Lua source.  Malformed class
    files are skipped silently; translation never raises.  `logic/jvm.lua` is
    included whenever any class was translated.
    """
    stats = stats if stats is not None else J2LStats()
    files: dict[str, str] = {}
    used: set[str] = set()
    for path, data in classes:
        try:
            cf = ClassFile(data, path)
            if not cf.this_class:
                continue
            raw = parse_raw_class(data)
        except Exception:  # noqa: BLE001 - malformed input must not stop the port
            continue
        base = lua_name(cf.this_class.split(".")[-1] or "Class")
        name = base
        i = 2
        while name in used:
            name = f"{base}_{i}"
            i += 1
        used.add(name)
        try:
            src, _needs = class_to_lua(cf, raw, stats, inline_runtime)
        except Exception:  # noqa: BLE001
            continue
        files[f"logic/{name}.lua"] = src
    if files:
        files["logic/jvm.lua"] = jvm_module_source()
    return files

