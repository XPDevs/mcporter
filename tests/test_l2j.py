"""Tests for the Lua -> Java translator (`mcporter.l2j`).

Three layers:

1. hand-built ASTs for individual constructs (no parser needed);
2. real Lua source through `mcporter.luaparse`;
3. end-to-end: emit, compile with javac when a JDK is available, run the
   program and compare its stdout with what Lua produces.

The compile/run tests skip (with a clear message) when javac is missing, so
the suite stays dependency-free.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcporter import lua_ast as A                       # noqa: E402
from mcporter.l2j import (                              # noqa: E402
    LuaTranslation, _find_tool, check_java, compile_java, java_class_name,
    lua_to_java, run_java, translate_lua_file, translate_lua_files,
)

# A JDK on PATH, or one unpacked under /tmp/tools by the test environment.
JAVAC = shutil.which("javac") or _find_tool("javac")
JAVA = shutil.which("java") or _find_tool("java")


def num(value: float) -> A.Number:
    return A.Number(value=float(value), raw=str(value))


def text(value: str) -> A.Str:
    return A.Str(value=value)


def name(value: str) -> A.Name:
    return A.Name(id=value)


def block(*stats) -> A.Block:
    return A.Block(statements=list(stats))


class HandBuiltAstTest(unittest.TestCase):
    """Every construct is checked on an AST built by hand."""

    def java(self, *stats, class_name: str = "Hand", package: str = "") -> str:
        chunk = A.Chunk(body=block(*stats), source="hand-built")
        return lua_to_java(chunk, class_name, package).files[f"{class_name}.java"]

    def test_and_or_keep_short_circuit(self):
        src = self.java(
            A.Local(names=["x"], exprs=[num(1)]),
            A.Local(names=["y"], exprs=[
                A.BinOp(op="and", left=name("x"), right=num(2))]),
            A.Local(names=["z"], exprs=[
                A.BinOp(op="or", left=name("x"), right=num(3))]),
        )
        self.assertIn("LuaRuntime.and(", src)
        self.assertIn("LuaRuntime.or(", src)
        self.assertIn("java.util.function.Supplier<Object>", src)
        self.assertIn("return Double.valueOf(2.0);", src)

    def test_multiple_assignment_uses_temps(self):
        src = self.java(A.Local(names=["a", "b"], exprs=[num(1), num(2)]),
                        A.Assign(targets=[name("a"), name("b")],
                                 exprs=[name("b"), name("a")]))
        # both values are captured before any write
        self.assertIn("final Object _v", src)
        self.assertIn("a.v =", src)
        self.assertIn("b.v =", src)

    def test_numeric_for_has_negative_step_support(self):
        src = self.java(A.NumericFor(
            name="i", start=num(3), stop=num(1), step=num(-1),
            body=block(A.CallStat(call=A.Call(func=name("print"), args=[name("i")])))))
        self.assertIn("LuaRuntime.forPrep", src)
        self.assertIn("LuaRuntime.numForTest", src)
        self.assertIn("_step", src)
        self.assertIn("Double.valueOf(-1.0)", src)

    def test_method_call(self):
        src = self.java(A.Local(names=["obj"], exprs=[A.Table()]),
                        A.CallStat(call=A.MethodCall(
                            obj=name("obj"), name="speak", args=[num(1)])))
        self.assertIn('LuaRuntime.method(obj.v, "speak"', src)

    def test_table_fields_and_expansion(self):
        table = A.Table(fields=[
            A.TableField(kind="named", key=text("k"), value=num(1)),
            A.TableField(kind="keyed", key=num(2), value=text("v")),
            A.TableField(kind="item", value=A.Call(func=name("f"), args=[])),
        ])
        src = self.java(A.Local(names=["t"], exprs=[table]))
        self.assertIn('{"k", Double.valueOf(1.0)}', src)
        self.assertIn('{Double.valueOf(2.0), "v"}', src)
        self.assertIn("LuaRuntime.EXPAND", src)

    def test_closure_captures_parent_cell(self):
        inner = A.FunctionExpr(params=[], body=block(
            A.Assign(targets=[name("n")],
                     exprs=[A.BinOp(op="+", left=name("n"), right=num(1))]),
            A.Return(exprs=[name("n")])))
        src = self.java(A.Local(names=["n"], exprs=[num(0)]),
                        A.Local(names=["f"], exprs=[inner]))
        self.assertIn("new Cell[] {n}", src)
        self.assertIn("private static Object[] fn1(final Cell[] up", src)
        self.assertIn("up[0].v", src)

    def test_multiple_returns_and_varargs(self):
        fn = A.FunctionExpr(params=["a"], vararg=True, body=block(
            A.Return(exprs=[name("a"), A.Vararg()])))
        src = self.java(A.Local(names=["f"], exprs=[fn]))
        self.assertIn("LuaRuntime.varargs(args, 1)", src)
        self.assertIn("LuaRuntime.ret(a.v, varargs)", src)

    def test_goto_continue_becomes_java_continue(self):
        body = block(
            A.If(clauses=[(A.BinOp(op="==", left=name("i"), right=num(2)),
                           block(A.Goto(label="continue")))]),
            A.Label(name="continue"))
        src = self.java(A.NumericFor(name="i", start=num(1), stop=num(3), body=body))
        self.assertIn("continue;", src)
        translation = lua_to_java(A.Chunk(body=block(
            A.NumericFor(name="i", start=num(1), stop=num(3), body=body))), "G")
        self.assertEqual(translation.warnings, [])

    def test_other_goto_warns(self):
        translation = lua_to_java(A.Chunk(body=block(A.Goto(label="somewhere"))), "G")
        self.assertTrue(any("goto 'somewhere'" in w for w in translation.warnings))
        self.assertIn("TODO(lua->java)", translation.files["G.java"])

    def test_close_attribute_warns(self):
        translation = lua_to_java(A.Chunk(body=block(
            A.Local(names=["f"], exprs=[num(1)], attribs=["close"]))), "C")
        self.assertTrue(any("<close>" in w for w in translation.warnings))

    def test_return_null_is_not_varargs_ambiguous(self):
        src = self.java(A.Return(exprs=[A.Nil()]))
        self.assertIn("return new Object[] {null};", src)
        self.assertNotIn("LuaRuntime.ret((Object) null)", src)

    def test_package_and_main(self):
        src = self.java(A.Return(exprs=[num(1)]), class_name="Pack", package="demo.pkg")
        self.assertIn("package demo.pkg;", src)
        self.assertIn("public static void main(String[] args)", src)
        self.assertIn("public final class Pack", src)


class SourceTranslationTest(unittest.TestCase):
    """Real Lua source, parsed by mcporter.luaparse."""

    def translate(self, source: str, class_name: str = "Src") -> LuaTranslation:
        return lua_to_java(source, class_name)

    def test_globals_and_library_calls(self):
        tr = self.translate('print(string.format("%d", 1))\n')
        src = tr.files["Src.java"]
        self.assertIn('LuaRuntime.std("print"', src)
        self.assertIn('LuaRuntime.std("string", "format"', src)

    def test_shadowed_global_is_a_value(self):
        tr = self.translate("local print = function(x) return x end\nprint(1)\n")
        src = tr.files["Src.java"]
        self.assertIn("LuaRuntime.call(print.v", src)
        self.assertNotIn('LuaRuntime.std("print"', src)

    def test_local_function_recursion(self):
        tr = self.translate("local function f(n) if n <= 1 then return 1 end "
                            "return n * f(n - 1) end\nreturn f(4)\n")
        src = tr.files["Src.java"]
        self.assertIn("new Cell[] {f}", src)
        self.assertIn("LuaRuntime.mul", src)

    def test_while_repeat_if(self):
        tr = self.translate("local i = 0\nwhile i < 3 do i = i + 1 end\n"
                            "repeat i = i - 1 until i <= 0\n"
                            "if i > 1 then i = 1 elseif i < 0 then i = 0 else i = 2 end\n")
        src = tr.files["Src.java"]
        self.assertIn("while (LuaRuntime.truthy", src)
        self.assertIn("while (true) {", src)
        self.assertIn("} else if (LuaRuntime.truthy", src)
        self.assertIn("} else {", src)

    def test_generic_for_pairs(self):
        tr = self.translate("for k, v in pairs({a = 1}) do print(k, v) end\n")
        src = tr.files["Src.java"]
        self.assertIn("LuaRuntime.iterInit", src)
        self.assertIn("LuaRuntime.iterNext", src)

    def test_string_method_and_concat(self):
        tr = self.translate('return ("hi"):upper() .. "!"\n')
        src = tr.files["Src.java"]
        self.assertIn('LuaRuntime.method("hi", "upper"', src)
        self.assertIn("LuaRuntime.concat", src)

    def test_class_name_sanitising(self):
        self.assertEqual(java_class_name("my-script"), "MyScript")
        self.assertEqual(java_class_name("2cool"), "Lua2cool")
        self.assertEqual(java_class_name(""), "LuaChunk")
        self.assertEqual(java_class_name("class"), "Class")
        self.assertEqual(java_class_name("_"), "LuaChunk")

    def test_every_translation_ships_the_runtime(self):
        tr = self.translate("return 1\n")
        for name in ("LuaRuntime.java", "LuaTable.java", "LuaFunction.java",
                     "Cell.java", "LuaError.java", "LuaCoroutine.java"):
            self.assertIn(name, tr.files)


class FileApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mcporter_l2j_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name: str, source: str) -> str:
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        return path

    def test_translate_lua_file_writes_sources(self):
        path = self._write("hello.lua", 'print("hi")\n')
        out = os.path.join(self.tmp, "out")
        tr = translate_lua_file(path, out)
        self.assertEqual(tr.class_name, "Hello")
        self.assertTrue(os.path.isfile(os.path.join(out, "Hello.java")))
        self.assertTrue(os.path.isfile(os.path.join(out, "LuaRuntime.java")))

    def test_batch_writes_runtime_once(self):
        a = self._write("a.lua", "return 1\n")
        b = self._write("b.lua", "return 2\n")
        out = os.path.join(self.tmp, "out")
        translations = translate_lua_files([a, b], out)
        self.assertEqual([t.class_name for t in translations], ["A", "B"])
        self.assertTrue(os.path.isfile(os.path.join(out, "A.java")))
        self.assertTrue(os.path.isfile(os.path.join(out, "B.java")))
        self.assertEqual(sorted(os.listdir(out)).count("LuaRuntime.java"), 1)

    def test_check_java_reports_syntax_errors(self):
        bad = os.path.join(self.tmp, "bad")
        os.makedirs(bad)
        with open(os.path.join(bad, "Bad.java"), "w", encoding="utf-8") as fh:
            fh.write("public class Bad { void x() { this is not java } }\n")
        if not JAVAC:
            self.skipTest("javac not installed")
        errors = check_java(bad, JAVAC)
        self.assertTrue(errors)
        self.assertTrue(any("error" in line for line in errors))


@unittest.skipUnless(JAVAC and JAVA, "needs a JDK (javac and java)")
class CompileAndRunTest(unittest.TestCase):
    """The real check: compile the generated program and run it."""

    SOURCE = """
local function fib(n)
  if n < 2 then return n end
  return fib(n - 1) + fib(n - 2)
end

local t = {}
for i = 1, 5 do t[i] = i * i end
print(fib(10), #t, table.concat(t, ","))

local total = 0
for k, v in pairs({a = 1, b = 2, c = 3}) do total = total + v end
print(total)

local function counter()
  local n = 0
  return function() n = n + 1; return n end
end
local c = counter()
print(c(), c(), c())

print(string.format("%d|%s|%.2f", 7, "x", 1 / 4))
print(("Hello"):upper(), string.sub("abcdef", 2, -2))
print(math.floor(3.7), 7 // 2, 7 % 3, 2 ^ 10)
print(string.find("abc123", "(%d+)"))
print(string.gsub("hello world", "o", "0"))
print(table.unpack({1, 2, 3}))
local ok, err = pcall(function() error("boom") end)
print(ok, err)
local mt = {__add = function(a, b) return a.v + b.v end,
            __tostring = function(a) return "V(" .. a.v .. ")" end}
local a = setmetatable({v = 4}, mt)
print(tostring(a + {v = 5}))
local words = {}
for w in string.gmatch("the quick brown fox", "%a+") do words[#words + 1] = w end
print(table.concat(words, "/"))
print(type(nil), type(1), type("x"), tostring(nil), tostring(true))
print(pcall(function() local x = nil; return x.y end))
print(string.gsub("a1b2", "%d", {["1"] = "one"}))
print(string.format("%.1f|%q|%05d", 3.25, "x", 42))
local args, up, varargs = "a", "b", 3
print(args, up, varargs)
local m = {}
for i = 1, 3 do m[i] = function() return i end end
print(m[1](), m[3]())
"""

    EXPECTED = "\n".join([
        "55\t5\t1,4,9,16,25",
        "6",
        "1\t2\t3",
        "7|x|0.25",
        "HELLO\tbcde",
        "3\t3\t1\t1024",
        "4\t6\t123",
        "hell0 w0rld\t2",
        "1\t2\t3",
        "false\tboom",
        "9",
        "the/quick/brown/fox",
        "nil\tnumber\tstring\tnil\ttrue",
        "false\tattempt to index a nil value",
        "aoneb2\t2",
        "3.2|\"x\"|00042",
        "a\tb\t3",
        "1\t3",
        "",
    ])

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mcporter_run_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_translated_program_compiles_and_runs(self):
        out = os.path.join(self.tmp, "src")
        tr = lua_to_java(self.SOURCE, "RunMe")
        self.assertEqual(tr.warnings, [])
        os.makedirs(out)
        for name, source in tr.files.items():
            with open(os.path.join(out, name), "w", encoding="utf-8") as fh:
                fh.write(source)

        self.assertEqual(check_java(out, JAVAC), [])

        classes = os.path.join(self.tmp, "classes")
        os.makedirs(classes)
        subprocess.run([JAVAC, "-encoding", "UTF-8", "-d", classes]
                       + [os.path.join(out, n) for n in os.listdir(out)
                          if n.endswith(".java")],
                       check=True, capture_output=True, timeout=300)
        proc = subprocess.run([JAVA, "-cp", classes, "RunMe"],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, self.EXPECTED)


class CoroutineAndUtf8Test(unittest.TestCase):
    """Stackful coroutines and the `utf8` library in the Java runtime.

    `coroutine.yield` has to suspend a call stack, which a transpiler cannot
    do by rewriting; the runtime runs each coroutine on its own thread and
    hands values across, so these checks are about behaviour, not shape.
    """

    SOURCE = """
local co = coroutine.create(function(a, b)
  print("start", a, b)
  local x = coroutine.yield(a + b)
  print("got", x)
  local y = coroutine.yield(x * 2)
  print("got", y)
  return "done", y + 1
end)
print(coroutine.status(co))
print(coroutine.resume(co, 1, 2))
print(coroutine.status(co))
print(coroutine.resume(co, 10))
print(coroutine.resume(co, 20))
print(coroutine.status(co))
print(coroutine.resume(co))

local gen = coroutine.wrap(function()
  for i = 1, 3 do coroutine.yield(i) end
  return 99
end)
print(gen(), gen(), gen(), gen())
local ok, err = pcall(gen)
print(ok, err)

local outer = coroutine.create(function()
  local inner = coroutine.create(function() coroutine.yield("i") end)
  print(coroutine.resume(inner))
  coroutine.yield("o")
end)
print(coroutine.resume(outer))
print(coroutine.resume(outer))
print(coroutine.status(outer))

local bad = coroutine.create(function()
  local x = nil
  return x.y
end)
print(coroutine.resume(bad))
print(coroutine.status(bad))

local closed = coroutine.create(function() coroutine.yield(1) end)
print(coroutine.resume(closed))
print(coroutine.close(closed))
print(coroutine.status(closed))
print(coroutine.resume(closed))

local a, b = coroutine.running()
print(type(a), b)
local inside = coroutine.create(function()
  local t, ismain = coroutine.running()
  print("inside", type(t), ismain, coroutine.isyieldable())
end)
print(coroutine.resume(inside))
print(coroutine.isyieldable())

print(utf8.len("héllo"), utf8.char(72, 105))
print(utf8.codepoint("héllo", 1, 2))
print(utf8.offset("abc", 2), utf8.offset("abc", -1))
local hex = {}
for pos, cp in utf8.codes("Ab") do hex[#hex + 1] = pos .. ":" .. cp end
print(table.concat(hex, ","))
"""

    EXPECTED = "\n".join([
        "suspended",
        "start\t1\t2",
        "true\t3",
        "suspended",
        "got\t10",
        "true\t20",
        "got\t20",
        "true\tdone\t21",
        "dead",
        "false\tcannot resume dead coroutine",
        "1\t2\t3\t99",
        "false\tcannot resume dead coroutine",
        "true\ti",
        "true\to",
        "true",
        "dead",
        "false\tattempt to index a nil value",
        "dead",
        "true\t1",
        "true",
        "dead",
        "false\tcannot resume dead coroutine",
        "nil\ttrue",
        "inside\tthread\tfalse\ttrue",
        "true",
        "false",
        "5\tHi",
        "104\t233",
        "2\t3",
        "1:65,2:98",
        "",
    ])

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mcporter_co_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_coroutines_and_utf8_compile_and_run(self):
        tr = lua_to_java(self.SOURCE, "Coroutines")
        self.assertEqual(tr.warnings, [])
        out = os.path.join(self.tmp, "src")
        os.makedirs(out)
        for name, source in tr.files.items():
            with open(os.path.join(out, name), "w", encoding="utf-8") as fh:
                fh.write(source)
        self.assertEqual(check_java(out, JAVAC), [])
        classes = os.path.join(self.tmp, "classes")
        os.makedirs(classes)
        subprocess.run([JAVAC, "-encoding", "UTF-8", "-d", classes]
                       + [os.path.join(out, n) for n in os.listdir(out)
                          if n.endswith(".java")],
                       check=True, capture_output=True, timeout=300)
        proc = subprocess.run([JAVA, "-cp", classes, "Coroutines"],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, self.EXPECTED)


class GotoLoweringTest(unittest.TestCase):
    """A non-continue `goto` becomes a state machine, not a dropped jump."""

    def translate(self, source: str, class_name: str = "Got"):
        return lua_to_java(source, class_name)

    def test_backward_goto_becomes_a_dispatch_loop(self):
        tr = self.translate("local i = 0\n::again::\ni = i + 1\n"
                            "if i < 4 then goto again end\nprint(i)\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        self.assertRegex(src, r"_dispatch\d+: while \(true\) \{")
        self.assertRegex(src, r"switch \(_pc\d+\) \{")
        self.assertRegex(src, r"case 0: \{")
        self.assertRegex(src, r"continue _dispatch\d+;")
        self.assertRegex(src, r"break _dispatch\d+;")
        self.assertNotIn("TODO(lua->java)", src)

    def test_locals_are_hoisted_before_the_switch(self):
        # `step` is declared inside the loop segment and read on the next
        # iteration, and `acc` lives across two segments.
        tr = self.translate("local acc = 0\n::top::\nlocal step = 2\n"
                            "acc = acc + step\nif acc < 10 then goto top end\n"
                            "print(acc)\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        hoisted_acc = src.index("final Cell acc = Cell.of(null);")
        hoisted_step = src.index("final Cell step = Cell.of(null);")
        pc = src.index("int _pc")
        self.assertLess(hoisted_acc, pc)
        self.assertLess(hoisted_step, pc)
        # the original declaration becomes a plain assignment
        self.assertIn("acc.v = _v", src)
        self.assertIn("step.v = _v", src)
        self.assertNotIn("final Cell step = Cell.of(Double.valueOf(2.0));", src)

    def test_break_inside_a_dispatched_loop_is_labelled(self):
        tr = self.translate("for a = 1, 5 do\n  local tries = 0\n  ::retry::\n"
                            "  tries = tries + 1\n  if tries < 3 then goto retry end\n"
                            "  if a == 3 then break end\nend\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        self.assertRegex(src, r"break __for\d+;")
        self.assertNotRegex(src, r"(?m)^\s+break;$")

    def test_goto_out_of_nested_loops_uses_the_outer_machine(self):
        tr = self.translate("local found = -1\nfor a = 1, 10 do\n"
                            "  for b = 1, 10 do\n    if a * b == 12 then"
                            " found = a * 100 + b; goto out end\n"
                            "  end\nend\n::out::\nprint(found)\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        self.assertRegex(src, r"continue _dispatch\d+;")
        self.assertIn("case 1: {", src)

    def test_continue_idiom_inside_a_machine_is_labelled(self):
        tr = self.translate("::start::\nlocal sum = 0\nfor k = 1, 5 do\n"
                            "  if k % 2 == 0 then goto continue end\n"
                            "  sum = sum + k\n  ::continue::\nend\n"
                            "if sum < 9 then sum = sum + 100 end\n"
                            "print(sum)\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        self.assertRegex(src, r"continue __for\d+;")

    def test_each_function_gets_its_own_machine(self):
        tr = self.translate("local function a(n)\n  local i = 0\n  ::top::\n"
                            "  i = i + 1\n  if i < n then goto top end\n  return i\nend\n"
                            "local function b(n)\n  local i = n\n  ::down::\n"
                            "  i = i - 1\n  if i > 0 then goto down end\n  return i\nend\n"
                            "print(a(3), b(3))\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        # Names restart per method, so count the machines, not unique labels.
        dispatch_labels = re.findall(r"(_dispatch\d+): while", src)
        self.assertEqual(len(dispatch_labels), 2)
        self.assertEqual(len(re.findall(r"switch \(_pc\d+\)", src)), 2)

    def test_function_ending_in_goto_still_compiles(self):
        # The last statement of the method is a goto, so the dispatcher has no
        # fall-through; the generated trailing return must still be reachable
        # for javac.  The function is never called, so this does not hang.
        source = "local function spin()\n  local i = 0\n  ::forever::\n" \
                 "  i = i + 1\n  goto forever\nend\nprint(type(spin))\n"
        tr = self.translate(source)
        self.assertEqual(tr.warnings, [])
        if not JAVAC:
            self.skipTest("javac not installed")
        tmp = tempfile.mkdtemp(prefix="mcporter_goto_")
        try:
            for name, text in tr.files.items():
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            ok, messages, _classes = compile_java(tmp, javac=JAVAC)
            self.assertTrue(ok, messages)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_label_in_a_do_block_is_its_own_machine(self):
        tr = self.translate("local n = 0\ndo\n  ::inner::\n  n = n + 1\n"
                            "  if n < 2 then goto inner end\nend\nprint(n)\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        self.assertRegex(src, r"_dispatch\d+: while")
        self.assertIn("print", src)

    def test_label_in_repeat_body_is_lowered(self):
        # A goto that skips to a label before `until` must jump over the rest
        # of the body and then evaluate the condition, not re-run the block.
        tr = self.translate("local n = 0\nrepeat\n  n = n + 1\n"
                            "  if n == 2 then goto skip end\n"
                            "  print(\"n\", n)\n  ::skip::\nuntil n >= 3\n")
        self.assertEqual(tr.warnings, [])
        src = tr.files["Got.java"]
        self.assertRegex(src, r"_dispatch\d+: while")
        self.assertIn("repeat", src)

    def test_unresolved_goto_still_warns(self):
        tr = self.translate("goto nowhere\n")
        self.assertTrue(any("goto 'nowhere'" in w for w in tr.warnings))


@unittest.skipUnless(JAVAC and JAVA, "needs a JDK (javac and java)")
class GotoRunTest(unittest.TestCase):
    """Run a program full of goto shapes and compare it with real Lua."""

    SOURCE = """
local total, i = 0, 0
::again::
i = i + 1
total = total + i
if i < 4 then goto again end
print("total", total)

local x = 1
if x == 1 then goto skip end
x = 999
::skip::
print("x", x)

local acc = 0
::top::
local step = 2
acc = acc + step
if acc < 10 then goto top end
print("acc", acc)

local found = -1
for a = 1, 10 do
  for b = 1, 10 do
    if a * b == 12 then found = a * 100 + b; goto out end
  end
end
::out::
print("found", found)

local sum = 0
::start::
for k = 1, 5 do
  if k % 2 == 0 then goto continue end
  sum = sum + k
  ::continue::
end
if sum < 9 then sum = sum + 100 end
print("sum", sum)
goto finish
::finish::
local function search(n)
  local k = 0
  ::scan::
  k = k + 1
  if k * k < n then goto scan end
  return k
end
print("search", search(50))
"""

    EXPECTED = "\n".join([
        "total\t10",
        "x\t1",
        "acc\t10",
        "found\t206",
        "sum\t9",
        "search\t8",
        "",
    ])

    EDGE = """
local n = 0
do
  ::inner::
  n = n + 1
  if n < 2 then goto inner end
end
print("do", n)

local m = 0
::retry::
local ok = false
repeat
  m = m + 1
  ok = m >= 2
until ok
if m < 3 then goto retry end
print("repeat", m)

local x = 0
::top::
if x < 2 then
  ::nested::
  x = x + 1
  if x < 2 then goto nested end
  goto top
end
print("if", x)

local sum = 0
::again::
sum = sum + 1
if sum < 3 then goto again end
::done::
print("empty-tail", sum)

local r = 0
repeat
  r = r + 1
  if r == 2 then goto skip end
  print("skip", r)
  ::skip::
until r >= 3
"""

    EDGE_EXPECTED = "\n".join([
        "do\t2",
        "repeat\t3",
        "if\t2",
        "empty-tail\t3",
        "skip\t1",
        "skip\t3",
        "",
    ])

    def _run(self, source: str, class_name: str) -> str:
        tr = lua_to_java(source, class_name)
        self.assertEqual(tr.warnings, [])
        tmp = tempfile.mkdtemp(prefix="mcporter_gotorun_")
        self.addCleanup(shutil.rmtree, tmp, True)
        for name, text in tr.files.items():
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        ok, messages, classes = compile_java(tmp, javac=JAVAC)
        self.assertTrue(ok, messages)
        code, output = run_java(classes, class_name, java=JAVA)
        self.assertEqual(code, 0, output)
        return output

    def test_goto_program_matches_lua(self):
        self.assertEqual(self._run(self.SOURCE, "Gotos"), self.EXPECTED)

    def test_nested_blocks_and_repeat_match_lua(self):
        self.assertEqual(self._run(self.EDGE, "Edge"), self.EDGE_EXPECTED)


if __name__ == "__main__":
    unittest.main()
