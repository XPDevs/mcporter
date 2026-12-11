"""
A complete, dependency-free Lua lexer and parser.

This is the front end of the Lua -> Java direction of the translator.  It
accepts Lua 5.1 through 5.4 source (plus the LuaJIT/Luanti spellings that are
syntax-only, such as `goto`/`::label::` and `local x <const>`) and returns the
dataclass tree defined in :mod:`mcporter.lua_ast`.

The parser is deliberately strict: it rejects malformed source with a precise
1-based line/column position instead of guessing.  It is not a scanner: every
construct of the grammar is parsed into a real node, so the Java emitter never
has to re-read text.

Public API::

    parse(source, source_name="") -> Chunk
    parse_file(path)              -> Chunk
    tokenize(source, source_name="") -> list[Token]
    LuaSyntaxError(line, col, message, source="")
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from . import lua_ast as ast

__all__ = ["Token", "LuaSyntaxError", "tokenize", "parse", "parse_file"]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class LuaSyntaxError(Exception):
    """A syntax error with a 1-based source position."""

    def __init__(self, message: str, line: int = 1, col: int = 1,
                 source: str = "") -> None:
        self.message = message
        self.line = max(1, int(line))
        self.col = max(1, int(col))
        self.source = source or "<input>"
        super().__init__(str(self))

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.source}:{self.line}:{self.col}: {self.message}"


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------
@dataclass
class Token:
    kind: str        # "name" | "keyword" | "number" | "string" | "symbol" | "eof"
    value: object
    line: int = 1
    col: int = 1
    raw: str = ""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Token({self.kind!r}, {self.value!r}, line={self.line}, col={self.col})"


_KEYWORDS = frozenset({
    "and", "break", "do", "else", "elseif", "end", "false", "for", "function",
    "goto", "if", "in", "local", "nil", "not", "or", "repeat", "return",
    "then", "true", "until", "while",
})

_SYMBOLS3 = ("...",)
_SYMBOLS2 = ("==", "~=", "<=", ">=", "..", "//", "<<", ">>", "::")
_SYMBOLS1 = frozenset("+-*/%^#&~|<>=(){}[];:,.@")

_ESCAPES = {
    "a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
    "v": "\v", "\\": "\\", '"': '"', "'": "'",
}


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------
class _Lexer:
    def __init__(self, source: str, source_name: str = "") -> None:
        # Lua treats any of CRLF / CR / LF as one line break.  Normalising up
        # front keeps the position bookkeeping exact and matches long-string
        # semantics (where Lua also folds them to "\n").
        self.src = source.replace("\r\n", "\n").replace("\r", "\n")
        self.name = source_name or "<input>"
        self.n = len(self.src)
        self.i = 0
        self.line = 1
        self.col = 1
        self.tokens: list[Token] = []

    # -- position helpers ---------------------------------------------------
    def error(self, message: str, line: int | None = None,
              col: int | None = None) -> LuaSyntaxError:
        return LuaSyntaxError(message, line if line is not None else self.line,
                              col if col is not None else self.col, self.name)

    def _take(self) -> str:
        c = self.src[self.i]
        self.i += 1
        if c == "\n":
            self.line += 1
            self.col = 1
        else:
            self.col += 1
        return c

    def _advance_to(self, j: int) -> None:
        """Skip within the current line (no newlines allowed)."""
        self.col += j - self.i
        self.i = j

    # -- long brackets ------------------------------------------------------
    def _long_open(self, at: int) -> Optional[tuple[int, int]]:
        """If a long bracket starts at `at`, return (level, content_start)."""
        if at >= self.n or self.src[at] != "[":
            return None
        j = at + 1
        level = 0
        while j < self.n and self.src[j] == "=":
            level += 1
            j += 1
        if j < self.n and self.src[j] == "[":
            return level, j + 1
        return None

    def _read_long(self, opening: int, content_start: int, level: int,
                   kind: str, line: int, col: int) -> str:
        close = "]" + "=" * level + "]"
        end = self.src.find(close, content_start)
        if end < 0:
            raise self.error(f"unfinished long {kind}", line, col)
        content = self.src[content_start:end]
        if content.startswith("\n"):
            content = content[1:]
        consumed = self.src[opening:end + len(close)]
        newlines = consumed.count("\n")
        if newlines:
            self.line += newlines
            self.col = len(consumed) - consumed.rfind("\n")
        else:
            self.col += len(consumed)
        self.i = end + len(close)
        return content

    # -- strings ------------------------------------------------------------
    def _read_string(self, quote: str) -> str:
        line, col = self.line, self.col
        self._take()
        out: list[str] = []
        while True:
            if self.i >= self.n:
                raise self.error("unfinished string", line, col)
            c = self.src[self.i]
            if c == quote:
                self._take()
                return "".join(out)
            if c == "\n":
                raise self.error("unfinished string (newline in a short string)",
                                 line, col)
            if c == "\\":
                self._take()
                out.append(self._read_escape(line, col))
            else:
                out.append(self._take())

    def _read_escape(self, line: int, col: int) -> str:
        if self.i >= self.n:
            raise self.error("unfinished string", line, col)
        e = self._take()
        if e in _ESCAPES:
            return _ESCAPES[e]
        if e == "\n":
            return "\n"
        if e.isdigit():
            digits = e
            while len(digits) < 3 and self.i < self.n and self.src[self.i].isdigit():
                digits += self._take()
            value = int(digits, 10)
            if value > 255:
                raise self.error(f"decimal escape too large (\\{digits})", line, col)
            return chr(value)
        if e == "x":
            hexd = ""
            for _ in range(2):
                if self.i >= self.n or self.src[self.i] not in "0123456789abcdefABCDEF":
                    raise self.error("hexadecimal escape needs two digits", line, col)
                hexd += self._take()
            return chr(int(hexd, 16))
        if e == "u":
            if self.i >= self.n or self.src[self.i] != "{":
                raise self.error("missing '{' in \\u{XXXX} escape", line, col)
            self._take()
            hexd = ""
            while self.i < self.n and self.src[self.i] in "0123456789abcdefABCDEF":
                hexd += self._take()
            if not hexd or self.i >= self.n or self.src[self.i] != "}":
                raise self.error("malformed \\u{XXXX} escape", line, col)
            self._take()
            code = int(hexd, 16)
            if code > 0x10FFFF:
                raise self.error(f"Unicode escape out of range (\\u{{{hexd}}})",
                                 line, col)
            return chr(code)
        if e == "z":
            while self.i < self.n and self.src[self.i] in " \t\n\f\v":
                self._take()
            return ""
        raise self.error(f"invalid escape sequence '\\{e}'", line, col)

    # -- numbers ------------------------------------------------------------
    def _read_number(self, line: int, col: int) -> Token:
        src, n = self.src, self.n
        start = self.i
        if src[self.i] == "0" and self.i + 1 < n and src[self.i + 1] in "xX":
            j = self.i + 2
            while j < n and src[j] in "0123456789abcdefABCDEF":
                j += 1
            if j < n and src[j] == "." and not (j + 1 < n and src[j + 1] == "."):
                j += 1
                while j < n and src[j] in "0123456789abcdefABCDEF":
                    j += 1
            if j < n and src[j] in "pP":
                j += 1
                if j < n and src[j] in "+-":
                    j += 1
                exp_start = j
                while j < n and src[j].isdigit():
                    j += 1
                if j == exp_start:
                    raise self.error("malformed number (missing exponent digits)",
                                     line, col)
            raw = src[start:j]
            try:
                value = float.fromhex(raw)
            except ValueError:
                raise self.error(f"malformed number '{raw}'", line, col)
            if j < n and (src[j].isalnum() or src[j] == "_"):
                raise self.error("malformed number", line, col)
            self._advance_to(j)
            return Token("number", value, line, col, raw)

        j = self.i
        while j < n and src[j].isdigit():
            j += 1
        if j < n and src[j] == "." and not (j + 1 < n and src[j + 1] == "."):
            j += 1
            while j < n and src[j].isdigit():
                j += 1
        if j < n and src[j] in "eE":
            j += 1
            if j < n and src[j] in "+-":
                j += 1
            exp_start = j
            while j < n and src[j].isdigit():
                j += 1
            if j == exp_start:
                raise self.error("malformed number (missing exponent digits)",
                                 line, col)
        raw = src[start:j]
        try:
            value = float(raw)
        except ValueError:
            raise self.error(f"malformed number '{raw}'", line, col)
        if j < n and (src[j].isalnum() or src[j] == "_"):
            raise self.error("malformed number", line, col)
        self._advance_to(j)
        return Token("number", value, line, col, raw)

    # -- main loop ----------------------------------------------------------
    def run(self) -> list[Token]:
        src, n = self.src, self.n
        # UTF-8 BOM and a UNIX shebang line are both legal at the very start.
        if src.startswith("\ufeff"):
            self.i += 1
        if src.startswith("#!", self.i):
            while self.i < n and src[self.i] != "\n":
                self.i += 1
            self.col = 1
        while self.i < n:
            c = src[self.i]
            if c in " \t\f\v":
                self._take()
                continue
            if c == "\n":
                self._take()
                continue
            # comments
            if c == "-" and self.i + 1 < n and src[self.i + 1] == "-":
                line, col = self.line, self.col
                opening = self._long_open(self.i + 2)
                if opening is not None:
                    level, start = opening
                    self._read_long(self.i + 2, start, level, "comment", line, col)
                else:
                    while self.i < n and src[self.i] != "\n":
                        self._take()
                continue
            line, col = self.line, self.col
            if c == "'" or c == '"':
                value = self._read_string(c)
                self.tokens.append(Token("string", value, line, col))
                continue
            if c.isdigit() or (c == "." and self.i + 1 < n and src[self.i + 1].isdigit()):
                self.tokens.append(self._read_number(line, col))
                continue
            if c.isalpha() or c == "_":
                j = self.i + 1
                while j < n and (src[j].isalnum() or src[j] == "_"):
                    j += 1
                word = src[self.i:j]
                self._advance_to(j)
                if word in _KEYWORDS:
                    self.tokens.append(Token("keyword", word, line, col))
                else:
                    self.tokens.append(Token("name", word, line, col))
                continue
            if c == "[":
                opening = self._long_open(self.i)
                if opening is not None:
                    level, start = opening
                    value = self._read_long(self.i, start, level, "string", line, col)
                    self.tokens.append(Token("string", value, line, col))
                    continue
                self._take()
                self.tokens.append(Token("symbol", "[", line, col))
                continue
            matched = False
            for sym in _SYMBOLS3 + _SYMBOLS2:
                if src.startswith(sym, self.i):
                    self._advance_to(self.i + len(sym))
                    self.tokens.append(Token("symbol", sym, line, col))
                    matched = True
                    break
            if matched:
                continue
            if c in _SYMBOLS1:
                self._take()
                self.tokens.append(Token("symbol", c, line, col))
                continue
            raise self.error(f"unexpected character {c!r}", line, col)
        self.tokens.append(Token("eof", None, self.line, self.col))
        return self.tokens


def tokenize(source: str, source_name: str = "") -> list[Token]:
    """Return the token list of `source` (the last token is always EOF)."""
    if not isinstance(source, str):
        raise TypeError("source must be a string")
    return _Lexer(source, source_name).run()


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
# Lua's operator priorities (left, right).  A right priority lower than the
# left one makes the operator right associative.
_BINARY_PRIORITY: dict[str, tuple[int, int]] = {
    "or": (1, 1),
    "and": (2, 2),
    "<": (3, 3), ">": (3, 3), "<=": (3, 3), ">=": (3, 3), "~=": (3, 3), "==": (3, 3),
    "|": (4, 4),
    "~": (5, 5),
    "&": (6, 6),
    "<<": (7, 7), ">>": (7, 7),
    "..": (9, 8),
    "+": (10, 10), "-": (10, 10),
    "*": (11, 11), "/": (11, 11), "//": (11, 11), "%": (11, 11),
    "^": (14, 13),
}
_UNARY_PRIORITY = 12
_BLOCK_END = frozenset({"end", "else", "elseif", "until"})


class _Parser:
    def __init__(self, tokens: list[Token], source_name: str = "") -> None:
        self.tokens = tokens
        self.pos = 0
        self.source = source_name or "<input>"
        self.loop_depth = 0

    # -- token helpers ------------------------------------------------------
    @property
    def tok(self) -> Token:
        return self.tokens[self.pos]

    def peek(self, offset: int = 1) -> Token:
        return self.tokens[min(self.pos + offset, len(self.tokens) - 1)]

    def advance(self) -> Token:
        t = self.tokens[self.pos]
        if t.kind != "eof":
            self.pos += 1
        return t

    def at(self, kind: str, value=None) -> bool:
        t = self.tokens[self.pos]
        return t.kind == kind and (value is None or t.value == value)

    def at_sym(self, value: str) -> bool:
        return self.at("symbol", value)

    def at_kw(self, value: str) -> bool:
        return self.at("keyword", value)

    def accept_sym(self, value: str) -> Optional[Token]:
        if self.at_sym(value):
            return self.advance()
        return None

    def accept_kw(self, value: str) -> Optional[Token]:
        if self.at_kw(value):
            return self.advance()
        return None

    def expect_sym(self, value: str, what: str | None = None) -> Token:
        if self.at_sym(value):
            return self.advance()
        raise self.error(f"expected '{what or value}', got {self.describe(self.tok)}")

    def expect_kw(self, value: str) -> Token:
        if self.at_kw(value):
            return self.advance()
        raise self.error(f"expected '{value}', got {self.describe(self.tok)}")

    def expect_name(self) -> Token:
        if self.at("name"):
            return self.advance()
        raise self.error(f"expected a name, got {self.describe(self.tok)}")

    def describe(self, t: Token) -> str:
        if t.kind == "eof":
            return "<eof>"
        if t.kind == "string":
            return "a string"
        if t.kind == "number":
            return f"number {t.raw or t.value}"
        return f"'{t.value}'"

    def error(self, message: str, tok: Token | None = None) -> LuaSyntaxError:
        t = tok or self.tok
        return LuaSyntaxError(message, t.line, t.col, self.source)

    # -- entry point --------------------------------------------------------
    def chunk(self) -> ast.Chunk:
        body = self.block()
        if not self.at("eof"):
            raise self.error(f"unexpected {self.describe(self.tok)} after the chunk")
        return ast.Chunk(body=body, source=self.source, line=1, col=1)

    # -- blocks -------------------------------------------------------------
    def block(self) -> ast.Block:
        start = self.tok
        statements: list[ast.Stat] = []
        while True:
            t = self.tok
            if t.kind == "eof":
                break
            if t.kind == "keyword" and t.value in _BLOCK_END:
                break
            if t.kind == "symbol" and t.value == ";":
                self.advance()
                statements.append(ast.Empty(line=t.line, col=t.col))
                continue
            stat, is_return = self.statement()
            statements.append(stat)
            if is_return:
                if self.at_sym(";"):
                    self.advance()
                t2 = self.tok
                if not (t2.kind == "eof" or
                        (t2.kind == "keyword" and t2.value in _BLOCK_END)):
                    raise self.error(
                        f"no statement is allowed after 'return' "
                        f"(found {self.describe(t2)})", t2)
                break
        return ast.Block(statements=statements, line=start.line, col=start.col)

    # -- statements ---------------------------------------------------------
    def statement(self) -> tuple[ast.Stat, bool]:
        t = self.tok
        if t.kind == "keyword":
            kw = t.value
            if kw == "local":
                return self.local_statement(), False
            if kw == "if":
                return self.if_statement(), False
            if kw == "while":
                return self.while_statement(), False
            if kw == "repeat":
                return self.repeat_statement(), False
            if kw == "for":
                return self.for_statement(), False
            if kw == "do":
                self.advance()
                body = self.block()
                self.expect_kw("end")
                return ast.Do(body=body, line=t.line, col=t.col), False
            if kw == "function":
                return self.function_statement(), False
            if kw == "return":
                return self.return_statement(), True
            if kw == "break":
                if self.loop_depth == 0:
                    raise self.error("'break' outside a loop", t)
                self.advance()
                return ast.Break(line=t.line, col=t.col), False
            if kw == "goto":
                self.advance()
                name = self.expect_name().value
                return ast.Goto(label=str(name), line=t.line, col=t.col), False
        if t.kind == "symbol" and t.value == "::":
            self.advance()
            name = self.expect_name().value
            self.expect_sym("::")
            return ast.Label(name=str(name), line=t.line, col=t.col), False

        first = self.suffixed_expr()
        if self.at_sym("=") or self.at_sym(","):
            targets: list[ast.Expr] = [first]
            while self.accept_sym(","):
                targets.append(self.suffixed_expr())
            for target in targets:
                if not isinstance(target, (ast.Name, ast.Index)):
                    raise self.error(
                        "cannot assign to this expression (only names and "
                        "indexed values can be assigned)", t)
            self.expect_sym("=")
            exprs = self.expr_list()
            return ast.Assign(targets=targets, exprs=exprs,
                              line=t.line, col=t.col), False
        if isinstance(first, (ast.Call, ast.MethodCall)):
            return ast.CallStat(call=first, line=t.line, col=t.col), False
        raise self.error(
            f"expected an assignment or a function call, got {self.describe(t)}", t)

    def local_statement(self) -> ast.Stat:
        start = self.expect_kw("local")
        if self.at_kw("function"):
            self.advance()
            name = self.expect_name().value
            func = self.func_body(start, str(name))
            return ast.LocalFunction(name=str(name), func=func,
                                     line=start.line, col=start.col)
        names: list[str] = []
        attribs: list[str] = []
        while True:
            names.append(str(self.expect_name().value))
            attrib = ""
            if self.accept_sym("<"):
                at_tok = self.expect_name()
                attrib = str(at_tok.value)
                if attrib not in ("const", "close"):
                    raise self.error(f"unknown attribute '<{attrib}>'", at_tok)
                self.expect_sym(">")
            attribs.append(attrib)
            if not self.accept_sym(","):
                break
        exprs = self.expr_list() if self.accept_sym("=") else []
        return ast.Local(names=names, exprs=exprs, attribs=attribs,
                         line=start.line, col=start.col)

    def if_statement(self) -> ast.Stat:
        start = self.expect_kw("if")
        clauses: list[tuple[ast.Expr, ast.Block]] = []
        cond = self.expr()
        self.expect_kw("then")
        clauses.append((cond, self.block()))
        orelse: Optional[ast.Block] = None
        while True:
            if self.accept_kw("elseif"):
                cond = self.expr()
                self.expect_kw("then")
                clauses.append((cond, self.block()))
                continue
            if self.accept_kw("else"):
                orelse = self.block()
            break
        self.expect_kw("end")
        return ast.If(clauses=clauses, orelse=orelse, line=start.line, col=start.col)

    def while_statement(self) -> ast.Stat:
        start = self.expect_kw("while")
        cond = self.expr()
        self.expect_kw("do")
        self.loop_depth += 1
        try:
            body = self.block()
        finally:
            self.loop_depth -= 1
        self.expect_kw("end")
        return ast.While(cond=cond, body=body, line=start.line, col=start.col)

    def repeat_statement(self) -> ast.Stat:
        start = self.expect_kw("repeat")
        self.loop_depth += 1
        try:
            body = self.block()
        finally:
            self.loop_depth -= 1
        self.expect_kw("until")
        cond = self.expr()
        return ast.Repeat(body=body, cond=cond, line=start.line, col=start.col)

    def for_statement(self) -> ast.Stat:
        start = self.expect_kw("for")
        first = str(self.expect_name().value)
        if self.accept_sym("="):
            begin = self.expr()
            self.expect_sym(",")
            stop = self.expr()
            step = self.expr() if self.accept_sym(",") else None
            self.expect_kw("do")
            self.loop_depth += 1
            try:
                body = self.block()
            finally:
                self.loop_depth -= 1
            self.expect_kw("end")
            return ast.NumericFor(name=first, start=begin, stop=stop, step=step,
                                  body=body, line=start.line, col=start.col)
        names = [first]
        while self.accept_sym(","):
            names.append(str(self.expect_name().value))
        self.expect_kw("in")
        exprs = self.expr_list()
        self.expect_kw("do")
        self.loop_depth += 1
        try:
            body = self.block()
        finally:
            self.loop_depth -= 1
        self.expect_kw("end")
        return ast.GenericFor(names=names, exprs=exprs, body=body,
                              line=start.line, col=start.col)

    def function_statement(self) -> ast.Stat:
        start = self.expect_kw("function")
        name_tok = self.expect_name()
        target: ast.Expr = ast.Name(id=str(name_tok.value),
                                    line=name_tok.line, col=name_tok.col)
        last = str(name_tok.value)
        while self.accept_sym("."):
            key_tok = self.expect_name()
            last = str(key_tok.value)
            target = ast.Index(obj=target,
                               key=ast.Str(value=last, line=key_tok.line,
                                           col=key_tok.col),
                               dot=True, line=key_tok.line, col=key_tok.col)
        implicit_self = False
        if self.accept_sym(":"):
            key_tok = self.expect_name()
            last = str(key_tok.value)
            target = ast.Index(obj=target,
                               key=ast.Str(value=last, line=key_tok.line,
                                           col=key_tok.col),
                               dot=True, line=key_tok.line, col=key_tok.col)
            implicit_self = True
        func = self.func_body(start, last)
        if implicit_self:
            func.params.insert(0, "self")
        return ast.Assign(targets=[target], exprs=[func],
                          line=start.line, col=start.col)

    def return_statement(self) -> ast.Return:
        start = self.expect_kw("return")
        if (self.at("eof") or self.at_sym(";")
                or (self.tok.kind == "keyword" and self.tok.value in _BLOCK_END)):
            return ast.Return(exprs=[], line=start.line, col=start.col)
        return ast.Return(exprs=self.expr_list(), line=start.line, col=start.col)

    # -- expressions --------------------------------------------------------
    def expr_list(self) -> list[ast.Expr]:
        out = [self.expr()]
        while self.accept_sym(","):
            out.append(self.expr())
        return out

    def expr(self) -> ast.Expr:
        return self.sub_expr(0)

    def sub_expr(self, limit: int) -> ast.Expr:
        t = self.tok
        if ((t.kind == "keyword" and t.value == "not")
                or (t.kind == "symbol" and t.value in ("-", "#", "~"))):
            self.advance()
            operand = self.sub_expr(_UNARY_PRIORITY)
            left: ast.Expr = ast.UnOp(op=str(t.value), operand=operand,
                                      line=t.line, col=t.col)
        else:
            left = self.simple_expr()
        while True:
            t = self.tok
            if t.kind not in ("symbol", "keyword"):
                break
            pri = _BINARY_PRIORITY.get(str(t.value))
            if pri is None or pri[0] <= limit:
                break
            self.advance()
            right = self.sub_expr(pri[1])
            left = ast.BinOp(op=str(t.value), left=left, right=right,
                             line=t.line, col=t.col)
        return left

    def simple_expr(self) -> ast.Expr:
        t = self.tok
        if t.kind == "number":
            self.advance()
            return ast.Number(value=float(t.value), raw=t.raw,
                              line=t.line, col=t.col)
        if t.kind == "string":
            self.advance()
            return ast.Str(value=str(t.value), line=t.line, col=t.col)
        if t.kind == "keyword":
            if t.value == "nil":
                self.advance()
                return ast.Nil(line=t.line, col=t.col)
            if t.value == "true":
                self.advance()
                return ast.Bool(value=True, line=t.line, col=t.col)
            if t.value == "false":
                self.advance()
                return ast.Bool(value=False, line=t.line, col=t.col)
            if t.value == "function":
                self.advance()
                return self.func_body(t, None)
        if t.kind == "symbol":
            if t.value == "...":
                self.advance()
                return ast.Vararg(line=t.line, col=t.col)
            if t.value == "{":
                return self.table()
        return self.suffixed_expr()

    def primary_expr(self) -> ast.Expr:
        t = self.tok
        if t.kind == "name":
            self.advance()
            return ast.Name(id=str(t.value), line=t.line, col=t.col)
        if t.kind == "symbol" and t.value == "(":
            self.advance()
            inner = self.expr()
            self.expect_sym(")")
            return ast.Paren(inner=inner, line=t.line, col=t.col)
        raise self.error(f"expected an expression, got {self.describe(t)}")

    def suffixed_expr(self) -> ast.Expr:
        expr = self.primary_expr()
        while True:
            t = self.tok
            if t.kind != "symbol":
                break
            if t.value == ".":
                self.advance()
                key_tok = self.expect_name()
                expr = ast.Index(obj=expr,
                                 key=ast.Str(value=str(key_tok.value),
                                             line=key_tok.line, col=key_tok.col),
                                 dot=True, line=t.line, col=t.col)
                continue
            if t.value == "[":
                self.advance()
                key = self.expr()
                self.expect_sym("]")
                expr = ast.Index(obj=expr, key=key, dot=False,
                                 line=t.line, col=t.col)
                continue
            if t.value == ":":
                self.advance()
                name_tok = self.expect_name()
                args = self.call_args()
                expr = ast.MethodCall(obj=expr, name=str(name_tok.value),
                                      args=args, line=t.line, col=t.col)
                continue
            if t.value == "(" or t.value == "{":
                args = self.call_args()
                expr = ast.Call(func=expr, args=args, line=t.line, col=t.col)
                continue
            break
        # `f"text"` is a call whose only argument is a string literal.
        if self.at("string"):
            args = self.call_args()
            expr = ast.Call(func=expr, args=args, line=t.line, col=t.col)
        return expr

    def call_args(self) -> list[ast.Expr]:
        t = self.tok
        if t.kind == "string":
            self.advance()
            return [ast.Str(value=str(t.value), line=t.line, col=t.col)]
        if t.kind == "symbol" and t.value == "{":
            return [self.table()]
        if t.kind == "symbol" and t.value == "(":
            self.advance()
            args: list[ast.Expr] = []
            if not self.at_sym(")"):
                args = self.expr_list()
            self.expect_sym(")")
            return args
        raise self.error(f"expected function arguments, got {self.describe(t)}")

    def table(self) -> ast.Table:
        start = self.expect_sym("{")
        fields: list[ast.TableField] = []
        while not self.at_sym("}"):
            t = self.tok
            if self.accept_sym("["):
                key = self.expr()
                self.expect_sym("]")
                self.expect_sym("=")
                value = self.expr()
                fields.append(ast.TableField(kind="keyed", key=key, value=value,
                                             line=t.line, col=t.col))
            elif (t.kind == "name" and self.peek().kind == "symbol"
                  and self.peek().value == "="):
                self.advance()
                self.advance()
                value = self.expr()
                fields.append(ast.TableField(
                    kind="named",
                    key=ast.Str(value=str(t.value), line=t.line, col=t.col),
                    value=value, line=t.line, col=t.col))
            else:
                fields.append(ast.TableField(kind="item", value=self.expr(),
                                             line=t.line, col=t.col))
            if not (self.accept_sym(",") or self.accept_sym(";")):
                break
        self.expect_sym("}")
        return ast.Table(fields=fields, line=start.line, col=start.col)

    def func_body(self, start: Token, name: Optional[str]) -> ast.FunctionExpr:
        self.expect_sym("(")
        params: list[str] = []
        vararg = False
        if not self.at_sym(")"):
            while True:
                if self.at_sym("..."):
                    self.advance()
                    vararg = True
                    break
                params.append(str(self.expect_name().value))
                if not self.accept_sym(","):
                    break
        self.expect_sym(")")
        saved_loop, self.loop_depth = self.loop_depth, 0
        try:
            body = self.block()
        finally:
            self.loop_depth = saved_loop
        if not self.at_kw("end"):
            raise self.error(
                f"expected 'end' (to close the function at line {start.line}), "
                f"got {self.describe(self.tok)}")
        self.advance()
        return ast.FunctionExpr(params=params, vararg=vararg, body=body,
                                name=name, line=start.line, col=start.col)


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------
def parse(source: str, source_name: str = "") -> ast.Chunk:
    """Parse Lua source text into a :class:`mcporter.lua_ast.Chunk`."""
    if not isinstance(source, str):
        raise TypeError("source must be a string")
    tokens = tokenize(source, source_name)
    parser = _Parser(tokens, source_name)
    try:
        return parser.chunk()
    except RecursionError:
        raise LuaSyntaxError("input is nested too deeply to parse",
                             parser.tok.line, parser.tok.col, parser.source) from None


def parse_file(path: str) -> ast.Chunk:
    """Parse a Lua source file (UTF-8, BOM tolerated)."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return parse(fh.read(), path)
