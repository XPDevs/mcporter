"""
The Lua abstract syntax tree shared by the parser (`luaparse.py`) and the
Java emitter (`l2j.py`).

The node set covers the whole Lua 5.1 - 5.4 grammar (and the LuaJIT
extensions that only need parser support, such as `goto`/labels and
`local x <const>`).  Every node stores the 1-based source line and column
so diagnostics and generated Java comments can point at the original code.

Nodes are plain dataclasses: the parser builds them, the emitter walks them,
and tests can build small trees by hand.  No behaviour lives here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------
@dataclass
class Node:
    line: int = field(default=0, kw_only=True)
    col: int = field(default=0, kw_only=True)


class Expr(Node):
    """Base class for expressions."""


class Stat(Node):
    """Base class for statements."""


# ---------------------------------------------------------------------------
# Literals and names
# ---------------------------------------------------------------------------
@dataclass
class Nil(Expr):
    pass


@dataclass
class Bool(Expr):
    value: bool = False


@dataclass
class Number(Expr):
    value: float = 0.0
    raw: str = ""            # original spelling ("0x10", "1e9", "3.0")


@dataclass
class Str(Expr):
    value: str = ""          # decoded Lua string value


@dataclass
class Vararg(Expr):
    pass


@dataclass
class Name(Expr):
    id: str = ""


# ---------------------------------------------------------------------------
# Composite expressions
# ---------------------------------------------------------------------------
@dataclass
class Index(Expr):
    """`obj[key]`, including the syntactic sugar `obj.key`."""
    obj: Expr = field(default_factory=Node)  # type: ignore[assignment]
    key: Expr = field(default_factory=Node)  # type: ignore[assignment]
    dot: bool = False        # True when written as `obj.key`


@dataclass
class Call(Expr):
    func: Expr = field(default_factory=Node)     # type: ignore[assignment]
    args: list[Expr] = field(default_factory=list)   # may be a single Table/Str


@dataclass
class MethodCall(Expr):
    """`obj:name(args)`."""
    obj: Expr = field(default_factory=Node)      # type: ignore[assignment]
    name: str = ""
    args: list[Expr] = field(default_factory=list)


@dataclass
class BinOp(Expr):
    op: str = ""             # + - * / // % ^ .. == ~= < <= > >= and or
    left: Expr = field(default_factory=Node)     # type: ignore[assignment]
    right: Expr = field(default_factory=Node)    # type: ignore[assignment]


@dataclass
class UnOp(Expr):
    op: str = ""             # - not # ~
    operand: Expr = field(default_factory=Node)  # type: ignore[assignment]


@dataclass
class Paren(Expr):
    inner: Expr = field(default_factory=Node)    # type: ignore[assignment]


@dataclass
class TableField(Node):
    kind: str = "item"       # "item" | "named" | "keyed"
    key: Optional[Expr] = None       # for "named" this is a Str node
    value: Optional[Expr] = None


@dataclass
class Table(Expr):
    fields: list[TableField] = field(default_factory=list)


@dataclass
class FunctionExpr(Expr):
    params: list[str] = field(default_factory=list)
    vararg: bool = False
    body: "Block" = field(default_factory=lambda: Block())
    name: Optional[str] = None       # set for `function a.b.c()` sugar


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------
@dataclass
class Block(Node):
    statements: list[Stat] = field(default_factory=list)


@dataclass
class Local(Stat):
    names: list[str] = field(default_factory=list)
    exprs: list[Expr] = field(default_factory=list)
    attribs: list[str] = field(default_factory=list)   # "", "const" or "close"


@dataclass
class LocalFunction(Stat):
    name: str = ""
    func: FunctionExpr = field(default_factory=FunctionExpr)


@dataclass
class Assign(Stat):
    targets: list[Expr] = field(default_factory=list)
    exprs: list[Expr] = field(default_factory=list)


@dataclass
class CallStat(Stat):
    call: Expr = field(default_factory=Node)     # type: ignore[assignment]


@dataclass
class Do(Stat):
    body: Block = field(default_factory=Block)


@dataclass
class While(Stat):
    cond: Expr = field(default_factory=Node)     # type: ignore[assignment]
    body: Block = field(default_factory=Block)


@dataclass
class Repeat(Stat):
    body: Block = field(default_factory=Block)
    cond: Expr = field(default_factory=Node)     # type: ignore[assignment]


@dataclass
class If(Stat):
    """`if c1 then b1 elseif c2 then b2 else b3 end`.

    `clauses` holds (condition, block) pairs; `orelse` is the optional
    final `else` block.
    """
    clauses: list[tuple[Expr, Block]] = field(default_factory=list)
    orelse: Optional[Block] = None


@dataclass
class NumericFor(Stat):
    name: str = ""
    start: Expr = field(default_factory=Node)    # type: ignore[assignment]
    stop: Expr = field(default_factory=Node)     # type: ignore[assignment]
    step: Optional[Expr] = None
    body: Block = field(default_factory=Block)


@dataclass
class GenericFor(Stat):
    names: list[str] = field(default_factory=list)
    exprs: list[Expr] = field(default_factory=list)
    body: Block = field(default_factory=Block)


@dataclass
class Return(Stat):
    exprs: list[Expr] = field(default_factory=list)


@dataclass
class Break(Stat):
    pass


@dataclass
class Goto(Stat):
    label: str = ""


@dataclass
class Label(Stat):
    name: str = ""


@dataclass
class Empty(Stat):
    """A bare `;` statement (Lua 5.2+ allows empty statements)."""


@dataclass
class Chunk(Node):
    body: Block = field(default_factory=Block)
    source: str = ""


# ---------------------------------------------------------------------------
# Small helpers used by both the parser and the emitter
# ---------------------------------------------------------------------------
def is_literal(expr: Expr) -> bool:
    return isinstance(expr, (Nil, Bool, Number, Str))


def literal_value(expr: Expr):
    if isinstance(expr, Nil):
        return None
    if isinstance(expr, Bool):
        return expr.value
    if isinstance(expr, Number):
        return expr.value
    if isinstance(expr, Str):
        return expr.value
    raise TypeError(f"not a literal: {type(expr).__name__}")


def walk(node: Node):
    """Yield every node in the tree, depth first (including `node`)."""
    yield node
    for child in _children(node):
        yield from walk(child)


def _children(node: Node):
    if isinstance(node, Index):
        yield node.obj
        yield node.key
    elif isinstance(node, Call):
        yield node.func
        yield from node.args
    elif isinstance(node, MethodCall):
        yield node.obj
        yield from node.args
    elif isinstance(node, BinOp):
        yield node.left
        yield node.right
    elif isinstance(node, UnOp):
        yield node.operand
    elif isinstance(node, Paren):
        yield node.inner
    elif isinstance(node, Table):
        for f in node.fields:
            if f.key is not None:
                yield f.key
            if f.value is not None:
                yield f.value
    elif isinstance(node, FunctionExpr):
        yield node.body
    elif isinstance(node, Block):
        yield from node.statements
    elif isinstance(node, Local):
        yield from node.exprs
    elif isinstance(node, LocalFunction):
        yield node.func
    elif isinstance(node, Assign):
        yield from node.targets
        yield from node.exprs
    elif isinstance(node, CallStat):
        yield node.call
    elif isinstance(node, Do):
        yield node.body
    elif isinstance(node, While):
        yield node.cond
        yield node.body
    elif isinstance(node, Repeat):
        yield node.body
        yield node.cond
    elif isinstance(node, If):
        for cond, block in node.clauses:
            yield cond
            yield block
        if node.orelse is not None:
            yield node.orelse
    elif isinstance(node, NumericFor):
        yield node.start
        yield node.stop
        if node.step is not None:
            yield node.step
        yield node.body
    elif isinstance(node, GenericFor):
        yield from node.exprs
        yield node.body
    elif isinstance(node, Return):
        yield from node.exprs
    elif isinstance(node, Chunk):
        yield node.body
