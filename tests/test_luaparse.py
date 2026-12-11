"""Tests for the Lua lexer/parser (:mod:`mcporter.luaparse`).

Run from the repository root with::

    python3 -m unittest tests.test_luaparse -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcporter import lua_ast as ast  # noqa: E402
from mcporter.luaparse import (  # noqa: E402
    LuaSyntaxError,
    parse,
    parse_file,
    tokenize,
)


def parse_ok(source: str, name: str = "test.lua") -> ast.Chunk:
    return parse(source, name)


def stats(source: str) -> list[ast.Stat]:
    return parse_ok(source).body.statements


def one(source: str) -> ast.Stat:
    stats_ = stats(source)
    assert len(stats_) == 1, f"expected one statement, got {len(stats_)}"
    return stats_[0]


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------
class LexerTest(unittest.TestCase):
    def test_token_kinds_and_positions(self):
        toks = tokenize("local x = 42\nx = x + 1\n")
        self.assertEqual(toks[0].kind, "keyword")
        self.assertEqual(toks[0].value, "local")
        self.assertEqual((toks[0].line, toks[0].col), (1, 1))
        self.assertEqual(toks[1].kind, "name")
        self.assertEqual((toks[1].line, toks[1].col), (1, 7))
        self.assertEqual(toks[2].value, "=")
        self.assertEqual(toks[3].kind, "number")
        self.assertEqual(toks[3].value, 42.0)
        self.assertEqual(toks[-1].kind, "eof")
        # second line starts at column 1
        self.assertEqual(toks[4].line, 2)

    def test_numbers(self):
        chunk = parse_ok("""
            local a = 0x1F
            local b = 0x1.8p1
            local c = 1e3
            local d = .5
            local e = 1.
            local f = 12
            local g = 0xA.8p0
        """)
        values = [s.exprs[0].value for s in chunk.body.statements]
        self.assertEqual(values, [31.0, 3.0, 1000.0, 0.5, 1.0, 12.0, 10.5])
        self.assertEqual(chunk.body.statements[0].exprs[0].raw, "0x1F")
        self.assertEqual(chunk.body.statements[1].exprs[0].raw, "0x1.8p1")

    def test_short_string_escapes(self):
        cases = {
            r'"a\nb"': "a\nb",
            r'"tab\there"': "tab\there",
            r'"quote\"inside"': 'quote"inside',
            r"'single\'quote'": "single'quote",
            r'"back\\slash"': "back\\slash",
            r'"\65\066"': "AB",
            r'"\x41\x62"': "Ab",
            r'"\u{48}\u{1F600}"': "H\U0001F600",
            '"a\\z   \n  b"': "ab",
            '"line\\\ncontinue"': "line\ncontinue",
            r'"\a\b\f\v\r"': "\a\b\f\v\r",
        }
        for literal, expected in cases.items():
            with self.subTest(literal=literal):
                node = one(f"local s = {literal}").exprs[0]
                self.assertIsInstance(node, ast.Str)
                self.assertEqual(node.value, expected)

    def test_long_strings(self):
        chunk = parse_ok('local a = [[hello\nworld]]\nlocal b = [==[x]]y]==]')
        self.assertEqual(chunk.body.statements[0].exprs[0].value, "hello\nworld")
        self.assertEqual(chunk.body.statements[1].exprs[0].value, "x]]y")
        # the newline right after the opening bracket is skipped
        self.assertEqual(one("local s = [[\nfirst]]").exprs[0].value, "first")

    def test_comments(self):
        src = """
        -- line comment with [[ not a long bracket
        local a = 1 --[[ inline ]] + 2
        --[==[ a long
        comment ]==]
        local b = 3
        """
        sts = stats(src)
        self.assertEqual(len(sts), 2)  # the inline comment does not split it
        self.assertEqual(sts[0].exprs[0].op, "+")
        self.assertEqual(sts[1].names, ["b"])

    def test_shebang_and_bom(self):
        chunk = parse_ok("#!/usr/bin/env lua\nprint(1)\n")
        self.assertEqual(len(chunk.body.statements), 1)
        chunk = parse_ok("\ufeffprint(1)\n")
        self.assertEqual(len(chunk.body.statements), 1)

    def test_unknown_char(self):
        with self.assertRaises(LuaSyntaxError) as cm:
            parse("local x = $")
        self.assertIn("unexpected character", cm.exception.message)
        self.assertEqual(cm.exception.line, 1)

    def test_unterminated_string(self):
        with self.assertRaises(LuaSyntaxError) as cm:
            parse('local s = "abc')
        self.assertIn("unfinished string", cm.exception.message)

    def test_invalid_escape(self):
        with self.assertRaises(LuaSyntaxError) as cm:
            parse(r'local s = "\q"')
        self.assertIn("invalid escape", cm.exception.message)

    def test_unterminated_long_comment(self):
        with self.assertRaises(LuaSyntaxError) as cm:
            parse("--[[ never closed")
        self.assertIn("unfinished long comment", cm.exception.message)


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------
class ExpressionTest(unittest.TestCase):
    def test_precedence_add_mul(self):
        e = one("local x = 1 + 2 * 3").exprs[0]
        self.assertIsInstance(e, ast.BinOp)
        self.assertEqual(e.op, "+")
        self.assertEqual(e.right.op, "*")

    def test_precedence_mul_add(self):
        e = one("local x = 2 * 3 + 4").exprs[0]
        self.assertEqual(e.op, "+")
        self.assertEqual(e.left.op, "*")

    def test_unary_below_power(self):
        e = one("local x = -2 ^ 2").exprs[0]
        self.assertIsInstance(e, ast.UnOp)
        self.assertEqual(e.op, "-")
        self.assertEqual(e.operand.op, "^")

    def test_power_right_assoc(self):
        e = one("local x = 2 ^ 3 ^ 2").exprs[0]
        self.assertEqual(e.op, "^")
        self.assertEqual(e.right.op, "^")

    def test_concat_right_assoc(self):
        e = one('local x = "a" .. "b" .. "c"').exprs[0]
        self.assertEqual(e.op, "..")
        self.assertEqual(e.right.op, "..")
        self.assertEqual(e.right.right.value, "c")

    def test_sub_left_assoc(self):
        e = one("local x = a - b - c").exprs[0]
        self.assertEqual(e.op, "-")
        self.assertEqual(e.left.op, "-")
        self.assertEqual(e.right.id, "c")

    def test_logical_precedence(self):
        e = one("local x = a or b and c").exprs[0]
        self.assertEqual(e.op, "or")
        self.assertEqual(e.right.op, "and")
        e = one("local x = a and not b").exprs[0]
        self.assertEqual(e.right.op, "not")

    def test_not_vs_comparison(self):
        # `not a == b` is `(not a) == b`
        e = one("local x = not a == b").exprs[0]
        self.assertEqual(e.op, "==")
        self.assertEqual(e.left.op, "not")

    def test_comparison_chain_left_assoc(self):
        e = one("local x = a < b == c").exprs[0]
        self.assertEqual(e.op, "==")
        self.assertEqual(e.left.op, "<")

    def test_bitwise_precedence(self):
        e = one("local x = a | b ~ c & d").exprs[0]
        self.assertEqual(e.op, "|")
        self.assertEqual(e.right.op, "~")
        self.assertEqual(e.right.right.op, "&")

    def test_shift_vs_add(self):
        e = one("local x = a << b + c").exprs[0]
        self.assertEqual(e.op, "<<")
        self.assertEqual(e.right.op, "+")

    def test_concat_vs_add(self):
        e = one('local x = 1 + 2 .. "a"').exprs[0]
        self.assertEqual(e.op, "..")
        self.assertEqual(e.left.op, "+")

    def test_length_and_floor_div(self):
        e = one("local x = #t // 2").exprs[0]
        self.assertEqual(e.op, "//")
        self.assertIsInstance(e.left, ast.UnOp)
        self.assertEqual(e.left.op, "#")

    def test_parens(self):
        e = one("local x = (1 + 2) * 3").exprs[0]
        self.assertIsInstance(e.left, ast.Paren)
        self.assertEqual(e.left.inner.op, "+")

    def test_index_forms(self):
        e = one("local x = a.b[1].c").exprs[0]
        self.assertIsInstance(e, ast.Index)
        self.assertTrue(e.dot)
        self.assertEqual(e.key.value, "c")
        self.assertIsInstance(e.obj, ast.Index)
        self.assertFalse(e.obj.dot)
        self.assertEqual(e.obj.key.value, 1.0)

    def test_call_forms(self):
        for src in ('f(1, 2)', 'f"text"', 'f {a = 1}', 'obj:m(1)', 'obj:m"x"',
                    'obj:m {1}'):
            with self.subTest(src=src):
                e = one(f"local x = {src}").exprs[0]
                self.assertIsInstance(e, (ast.Call, ast.MethodCall))

    def test_call_of_parenthesized_function(self):
        e = one("local x = (f)(1)").exprs[0]
        self.assertIsInstance(e, ast.Call)
        self.assertIsInstance(e.func, ast.Paren)

    def test_call_chain(self):
        e = one("local x = a.b():c().d").exprs[0]
        self.assertIsInstance(e, ast.Index)

    def test_vararg(self):
        e = one("local x = ...").exprs[0]
        self.assertIsInstance(e, ast.Vararg)

    def test_table_fields(self):
        t = one("local x = {1, 'two', name = 3, [4] = 'four'}").exprs[0]
        self.assertIsInstance(t, ast.Table)
        kinds = [f.kind for f in t.fields]
        self.assertEqual(kinds, ["item", "item", "named", "keyed"])
        self.assertEqual(t.fields[2].key.value, "name")
        self.assertEqual(t.fields[3].key.value, 4.0)

    def test_table_trailing_separators(self):
        t = one("local x = {1; 2; y = 3,}").exprs[0]
        self.assertEqual(len(t.fields), 3)


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------
class StatementTest(unittest.TestCase):
    def test_empty_chunk(self):
        chunk = parse_ok("-- nothing here\n")
        self.assertEqual(chunk.body.statements, [])

    def test_local_declarations(self):
        s = one("local a, b = 1, 2")
        self.assertIsInstance(s, ast.Local)
        self.assertEqual(s.names, ["a", "b"])
        self.assertEqual(len(s.exprs), 2)
        s = one("local a")
        self.assertEqual(s.exprs, [])

    def test_local_attributes(self):
        s = one("local a <const>, b <close> = 1, 2")
        self.assertEqual(s.attribs, ["const", "close"])
        s = one("local c <const> = 3")
        self.assertEqual(s.attribs, ["const"])

    def test_assignments(self):
        s = one("a, b.c[1] = 1, 2")
        self.assertIsInstance(s, ast.Assign)
        self.assertEqual(len(s.targets), 2)
        self.assertIsInstance(s.targets[1], ast.Index)

    def test_call_statements(self):
        for src in ("f()", "a.b:c(1)", 'print "hi"'):
            with self.subTest(src=src):
                s = one(src)
                self.assertIsInstance(s, ast.CallStat)

    def test_if_elseif_else(self):
        s = one("if a then x() elseif b then y() else z() end")
        self.assertIsInstance(s, ast.If)
        self.assertEqual(len(s.clauses), 2)
        self.assertEqual(s.clauses[0][0].id, "a")
        self.assertIsNotNone(s.orelse)

    def test_if_without_else(self):
        s = one("if a then x() end")
        self.assertIsNone(s.orelse)

    def test_while(self):
        s = one("while a < 10 do a = a + 1 end")
        self.assertIsInstance(s, ast.While)
        self.assertEqual(s.cond.op, "<")

    def test_repeat(self):
        s = one("repeat x() until done")
        self.assertIsInstance(s, ast.Repeat)
        self.assertIsInstance(s.cond, ast.Name)

    def test_do_block(self):
        s = one("do local x = 1 end")
        self.assertIsInstance(s, ast.Do)

    def test_numeric_for(self):
        s = one("for i = 1, 10, 2 do print(i) end")
        self.assertIsInstance(s, ast.NumericFor)
        self.assertEqual(s.name, "i")
        self.assertEqual(s.start.value, 1.0)
        self.assertEqual(s.stop.value, 10.0)
        self.assertEqual(s.step.value, 2.0)
        s = one("for i = 10, 1 do end")
        self.assertIsNone(s.step)

    def test_generic_for(self):
        s = one("for k, v in pairs(t) do end")
        self.assertIsInstance(s, ast.GenericFor)
        self.assertEqual(s.names, ["k", "v"])
        self.assertIsInstance(s.exprs[0], ast.Call)

    def test_function_definition(self):
        s = one("function M.sub:method(a, b) return a end")
        self.assertIsInstance(s, ast.Assign)
        target = s.targets[0]
        self.assertIsInstance(target, ast.Index)
        self.assertEqual(target.key.value, "method")
        fn = s.exprs[0]
        self.assertIsInstance(fn, ast.FunctionExpr)
        self.assertEqual(fn.name, "method")
        self.assertEqual(fn.params, ["self", "a", "b"])

    def test_function_definition_plain(self):
        s = one("function helper(x) end")
        self.assertEqual(s.targets[0].id, "helper")
        self.assertEqual(s.exprs[0].params, ["x"])

    def test_local_function(self):
        s = one("local function f(a, ...) return a end")
        self.assertIsInstance(s, ast.LocalFunction)
        self.assertEqual(s.name, "f")
        self.assertTrue(s.func.vararg)
        self.assertEqual(s.func.params, ["a"])

    def test_return_forms(self):
        self.assertEqual(one("return").exprs, [])
        self.assertEqual(len(one("return 1, 2").exprs), 2)
        self.assertEqual(len(one("return 1;").exprs), 1)
        s = one("local function f() return end")
        self.assertEqual(s.func.body.statements[0].exprs, [])

    def test_break_and_labels(self):
        s = one("while true do break end")
        self.assertIsInstance(s.body.statements[0], ast.Break)
        s = one("goto done")
        self.assertIsInstance(s, ast.Goto)
        self.assertEqual(s.label, "done")
        s = one("::done::")
        self.assertIsInstance(s, ast.Label)
        self.assertEqual(s.name, "done")

    def test_semicolons(self):
        sts = stats("local a = 1; local b = 2;")
        self.assertEqual(len([s for s in sts if isinstance(s, ast.Local)]), 2)

    def test_method_call_on_string_literal(self):
        e = one('local s = ("abc"):upper()').exprs[0]
        self.assertIsInstance(e, ast.MethodCall)
        self.assertEqual(e.name, "upper")


# ---------------------------------------------------------------------------
# Realistic corpora
# ---------------------------------------------------------------------------
CORPUS = {
    "turtle": """
        -- ComputerCraft style turtle miner
        local turtle = require("turtle")
        local fuelNeeded = 0
        local stats = {mined = 0, fuel = 0}
        local function digLine(len)
            for i = 1, len do
                while turtle.detect() do turtle.dig() end
                if turtle.getFuelLevel() < 10 then
                    turtle.refuel(1)
                end
                turtle.forward()
                fuelNeeded = fuelNeeded + 1
                stats.mined = stats.mined + 1
            end
        end
        for layer = 1, 3 do
            digLine(8)
            if layer % 2 == 1 then turtle.turnLeft() else turtle.turnRight() end
        end
        print(string.format("used %d fuel", fuelNeeded))
    """,
    "oop": """
        local Animal = {}
        Animal.__index = Animal
        function Animal.new(name, sound)
            local self = setmetatable({}, Animal)
            self.name = name
            self.sound = sound
            return self
        end
        function Animal:speak()
            return self.name .. " says " .. self.sound
        end
        local Dog = setmetatable({}, {__index = Animal})
        Dog.__index = Dog
        function Dog.new(name)
            local self = Animal.new(name, "woof")
            return setmetatable(self, Dog)
        end
        local d = Dog.new("Rex")
        assert(d:speak() == "Rex says woof")
    """,
    "strings": """
        local name, count, ratio = "widget", 3, 0.75
        print(string.format("%-10s %03d %.2f%%", name, count, ratio * 100))
        local parts = {}
        for word in string.gmatch("a,b,c", "([^,]+)") do
            table.insert(parts, word:upper())
        end
        print(table.concat(parts, "-"))
    """,
    "varargs": """
        local function sum(...)
            local total = 0
            for i = 1, select("#", ...) do
                total = total + (select(i, ...) or 0)
            end
            return total
        end
        local a, b = sum(1, 2, 3), sum()
        print(a, b, unpack({1, 2}))
    """,
    "closures": """
        local function counter(start)
            local count = start or 0
            return function()
                count = count + 1
                return count
            end, function() return count end
        end
        local next, peek = counter(10)
        next(); next()
        assert(peek() == 12)
    """,
    "longstring": """
        local doc = [==[
            Long strings keep "quotes" and \\backslashes.
            ]] ends the first level.
        ]==]
        local greeting = [[hello
        world]]
        print(#doc, #greeting)
    """,
    "state_machine": """
        local state = "idle"
        local function step(input)
            if input == "start" then goto start
            elseif input == "stop" then goto stop
            end
            do return state end
            ::start::
            state = "running"
            do return state end
            ::stop::
            state = "idle"
            return state
        end
        print(step("start"))
    """,
    "tables": """
        local t = {3, 1, 2, foo = "bar", ["x y"] = true}
        table.sort(t, function(a, b) return a > b end)
        local keys = {}
        for k in pairs(t) do keys[#keys + 1] = tostring(k) end
        table.sort(keys)
        print(table.concat(keys, ","))
        local nested = {a = {b = {c = 1}}}
        _ = nested.a.b.c
    """,
    "coroutine": """
        local co = coroutine.create(function(a)
            local b = coroutine.yield(a + 1)
            return b * 2
        end)
        local ok, value = coroutine.resume(co, 1)
        coroutine.resume(co, 5)
        print(ok, value)
    """,
    "numbers": """
        local x = 0xFF + 0x1p4 + 1e2 + .25
        local y = (x // 3) % 7 ^ 2
        local z = ~x & 0xFF | (y << 2) >> 1
        print(x, y, z, -x, not (x > y))
    """,
    "recursion": """
        local function fib(n)
            if n < 2 then return n end
            return fib(n - 1) + fib(n - 2)
        end
        local memo = {}
        local function fib2(n)
            if memo[n] then return memo[n] end
            local v = n < 2 and n or fib2(n - 1) + fib2(n - 2)
            memo[n] = v
            return v
        end
        print(fib(10), fib2(30))
    """,
    "swap": """
        local a, b, c = 1, 2, 3
        a, b, c = c, a, b
        local t = {}
        t.x, t.y = b, a
        print(a, b, c, t.x, t.y)
    """,
    "semicolons_and_attrs": """
        local name = "x"; local age <const> = 30;
        local fh <close> = nil;
        print(name, age, fh);
    """,
    "comments_only": """
        --[[
        Nothing but a long comment here.
        ]]--
        -- and a line comment
    """,
    "nested_blocks": """
        local total = 0
        do
            local i = 0
            while i < 10 do
                if i % 2 == 0 then
                    for j = 1, 3 do
                        total = total + j
                    end
                else
                    repeat
                        i = i + 1
                    until i % 3 == 0
                end
                i = i + 1
            end
        end
        print(total)
    """,
    "method_chains": """
        local builder = {}
        builder.__index = builder
        function builder:add(n) self.n = (self.n or 0) + n; return self end
        function builder:build() return {total = self.n or 0} end
        local result = setmetatable({}, builder):add(1):add(2):add(3):build()
        print(result.total)
    """,
}


class CorpusTest(unittest.TestCase):
    def test_corpus_parses(self):
        for name, source in CORPUS.items():
            with self.subTest(name=name):
                chunk = parse_ok(source, name + ".lua")
                self.assertIsInstance(chunk, ast.Chunk)
                self.assertIsInstance(chunk.body, ast.Block)

    def test_all_nodes_have_positions(self):
        for name, source in CORPUS.items():
            with self.subTest(name=name):
                chunk = parse_ok(source, name + ".lua")
                for node in ast.walk(chunk):
                    self.assertGreaterEqual(node.line, 1, type(node).__name__)
                    self.assertGreaterEqual(node.col, 1, type(node).__name__)

    def test_oop_corpus_shape(self):
        chunk = parse_ok(CORPUS["oop"])
        fns = [s for s in chunk.body.statements
               if isinstance(s, ast.Assign)
               and isinstance(s.exprs[0], ast.FunctionExpr)]
        self.assertGreaterEqual(len(fns), 3)

    def test_line_numbers_are_exact(self):
        chunk = parse_ok("local a = 1\nlocal b = 2\nif a then\n  b = 3\nend\n")
        self.assertEqual(chunk.body.statements[0].line, 1)
        self.assertEqual(chunk.body.statements[1].line, 2)
        self.assertEqual(chunk.body.statements[2].line, 3)
        self.assertEqual(chunk.body.statements[2].clauses[0][1].statements[0].line, 4)

    def test_every_construct_node_count(self):
        chunk = parse_ok(CORPUS["turtle"])
        kinds = {type(n).__name__ for n in ast.walk(chunk)}
        for wanted in ("NumericFor", "While", "If", "LocalFunction", "Call",
                       "Index", "BinOp", "Table"):
            self.assertIn(wanted, kinds)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class ErrorTest(unittest.TestCase):
    CASES = [
        ("x =", "expected an expression"),
        ("if x then y()", "expected 'end'"),
        ('local s = "abc', "unfinished string"),
        (r'local s = "\q"', "invalid escape"),
        ("return 1\nx = 2", "no statement is allowed after 'return'"),
        ("1 + 2", "expected an expression"),
        ("f(", "expected an expression"),
        ("a.b = 1 = 2", "expected an expression"),
        ("local x <foo> = 1", "unknown attribute"),
        ("f() = 1", "cannot assign"),
        ("local n = 1e", "malformed number"),
        ("local n = 123abc", "malformed number"),
        ("local s = [[abc", "unfinished long string"),
        ("break", "'break' outside a loop"),
        ("while true do f() end end", "unexpected 'end'"),
        ("local", "expected a name"),
        ("function f() return 1 return 2 end",
         "no statement is allowed after 'return'"),
        ("end", "unexpected 'end'"),
    ]

    def test_error_cases(self):
        for source, fragment in self.CASES:
            with self.subTest(source=source):
                with self.assertRaises(LuaSyntaxError) as cm:
                    parse(source, "bad.lua")
                self.assertIn(fragment, cm.exception.message)

    def test_error_has_position_and_source(self):
        with self.assertRaises(LuaSyntaxError) as cm:
            parse("local a = 1\nif a then\n", "script.lua")
        err = cm.exception
        self.assertEqual(err.source, "script.lua")
        self.assertEqual(err.line, 3)
        self.assertTrue(str(err).startswith("script.lua:3:"))
        self.assertGreaterEqual(err.col, 1)

    def test_error_is_not_a_crash(self):
        # random fragments must always raise LuaSyntaxError, never IndexError
        fragments = ["(", ")", "{", "}", "if", "for", "function", "local x =",
                     "a[", "a.", "::", "goto", "...", "return return", "= 1"]
        for src in fragments:
            with self.subTest(src=src):
                try:
                    parse(src)
                except LuaSyntaxError:
                    pass
                except Exception as exc:  # pragma: no cover - failure path
                    self.fail(f"{src!r} raised {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Robustness / API
# ---------------------------------------------------------------------------
class RobustnessTest(unittest.TestCase):
    def test_deeply_nested_blocks(self):
        depth = 200
        chunk = parse_ok("do\n" * depth + "end\n" * depth)
        node: ast.Node = chunk.body.statements[0]
        count = 1
        while isinstance(node, ast.Do) and node.body.statements:
            node = node.body.statements[0]
            count += 1
        self.assertEqual(count, depth)

    def test_deep_parentheses(self):
        depth = 100
        chunk = parse_ok("local x = " + "(" * depth + "1" + ")" * depth)
        self.assertEqual(len(chunk.body.statements), 1)

    def test_large_chunk(self):
        source = "".join(f"local v{i} = {i}\n" for i in range(2000))
        chunk = parse_ok(source)
        self.assertEqual(len(chunk.body.statements), 2000)

    def test_parse_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "script.lua")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("local x = 1\nreturn x\n")
            chunk = parse_file(path)
            self.assertEqual(chunk.source, path)
            self.assertEqual(len(chunk.body.statements), 2)

    def test_type_error_on_non_string(self):
        with self.assertRaises(TypeError):
            parse(None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
