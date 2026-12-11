"""
Tests for the standalone `translate.py` CLI.

The `java2lua` tests use one tiny compiled class embedded as base64, so they
run everywhere without a JDK.  It was produced from this source:

    public class Mini {
        private int n;
        public Mini(int n) { this.n = n; }
        public int twice() { return n * 2; }
        public static int add(int a, int b) { return a + b; }
        public String label(String s) {
            if (s == null) { return "none"; }
            return s + n;
        }
    }

`lua2java` tests only need Python; compilation and execution tests are
skipped when javac/java are not installed.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import translate  # noqa: E402
from mcporter import l2j, luacheck  # noqa: E402

MINI_CLASS_B64 = (
    "yv66vgAAADQAKQoAAgADBwAEDAAFAAYBABBqYXZhL2xhbmcvT2JqZWN0AQAGPGluaXQ+AQAD"
    "KClWCQAIAAkHAAoMAAsADAEABE1pbmkBAAFuAQABSQgADgEABG5vbmUHABABABdqYXZhL2xh"
    "bmcvU3RyaW5nQnVpbGRlcgoADwADCgAPABMMABQAFQEABmFwcGVuZAEALShMamF2YS9sYW5n"
    "L1N0cmluZzspTGphdmEvbGFuZy9TdHJpbmdCdWlsZGVyOwoADwAXDAAUABgBABwoSSlMamF2"
    "YS9sYW5nL1N0cmluZ0J1aWxkZXI7CgAPABoMABsAHAEACHRvU3RyaW5nAQAUKClMamF2YS9s"
    "YW5nL1N0cmluZzsBAAQoSSlWAQAEQ29kZQEAD0xpbmVOdW1iZXJUYWJsZQEABXR3aWNlAQAD"
    "KClJAQADYWRkAQAFKElJKUkBAAVsYWJlbAEAJihMamF2YS9sYW5nL1N0cmluZzspTGphdmEv"
    "bGFuZy9TdHJpbmc7AQANU3RhY2tNYXBUYWJsZQEAClNvdXJjZUZpbGUBAAlNaW5pLmphdmEA"
    "IQAIAAIAAAABAAIACwAMAAAABAABAAUAHQABAB4AAAAiAAIAAgAAAAoqtwABKhu1AAexAAAA"
    "AQAfAAAABgABAAAAAwABACAAIQABAB4AAAAfAAIAAQAAAAcqtAAHBWisAAAAAQAfAAAABgAB"
    "AAAABAAJACIAIwABAB4AAAAcAAIAAgAAAAQaG2CsAAAAAQAfAAAABgABAAAABQABACQAJQAB"
    "AB4AAABCAAIAAgAAAB0rxwAGEg2wuwAPWbcAESu2ABIqtAAHtgAWtgAZsAAAAAIAHwAAAAoA"
    "AgAAAAcABwAIACYAAAADAAEHAAEAJwAAAAIAKA=="
)

MINI_CLASS = base64.b64decode(MINI_CLASS_B64)

DEMO_LUA = """
local function fact(n)
  if n <= 1 then return 1 end
  return n * fact(n - 1)
end
local out = {}
for i = 1, 5 do out[#out + 1] = tostring(fact(i)) end
print("facts " .. table.concat(out, ","))
"""


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    """Call the CLI in-process and capture (code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = translate.main(argv)
    return code, out.getvalue(), err.getvalue()


def write_mini(directory: str, name: str = "Mini.class") -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as fh:
        fh.write(MINI_CLASS)
    return path


class JavaToLuaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mcporter_cli_")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_single_class_end_to_end(self):
        cls = write_mini(self.tmp)
        out = os.path.join(self.tmp, "out")
        code, stdout, stderr = run_cli(["java2lua", cls, "-o", out, "--check"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("java2lua:", stdout)
        for name in ("Mini.lua", "jvm.lua", "init.lua"):
            self.assertTrue(os.path.isfile(os.path.join(out, name)), name)
        for name in ("Mini.lua", "jvm.lua", "init.lua"):
            self.assertEqual(luacheck.check_file(os.path.join(out, name)), [], name)
        with open(os.path.join(out, "Mini.lua"), encoding="utf-8") as fh:
            lua = fh.read()
        self.assertIn("function Mini:twice()", lua)
        self.assertIn("function Mini.add(", lua)
        self.assertIn('return "none"', lua)
        self.assertIn("return Mini", lua)

    def test_jar_and_directory_inputs(self):
        jar = os.path.join(self.tmp, "mini.jar")
        with zipfile.ZipFile(jar, "w") as zf:
            zf.writestr("Mini.class", MINI_CLASS)
            zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        out_jar = os.path.join(self.tmp, "jarout")
        code, _stdout, stderr = run_cli(["j2l", jar, "-o", out_jar, "--quiet"])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(os.path.isfile(os.path.join(out_jar, "Mini.lua")))

        src = os.path.join(self.tmp, "classes")
        os.makedirs(src)
        write_mini(src)
        out_dir = os.path.join(self.tmp, "dirout")
        code, _stdout, stderr = run_cli(["java2lua", src, "-o", out_dir, "--quiet"])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(os.path.isfile(os.path.join(out_dir, "Mini.lua")))

    def test_json_summary(self):
        cls = write_mini(self.tmp)
        code, stdout, _stderr = run_cli(
            ["java2lua", cls, "-o", os.path.join(self.tmp, "o"), "--json", "--quiet"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["direction"], "java2lua")
        self.assertEqual(payload["classes"], 1)
        self.assertIn("Mini.lua", payload["files"])

    def test_rejects_missing_and_wrong_inputs(self):
        code, _out, err = run_cli(["java2lua", os.path.join(self.tmp, "nope.class")])
        self.assertEqual(code, 2)
        self.assertIn("input not found", err)
        text = os.path.join(self.tmp, "notes.txt")
        with open(text, "w", encoding="utf-8") as fh:
            fh.write("hi")
        code, _out, err = run_cli(["java2lua", text])
        self.assertEqual(code, 2)
        self.assertIn("not a .class", err)

    def test_translated_class_runs_in_lua(self):
        try:
            import lupa  # type: ignore
        except Exception:  # pragma: no cover - optional dependency
            self.skipTest("lupa is not installed")
        cls = write_mini(self.tmp)
        out = os.path.join(self.tmp, "run")
        self.assertEqual(run_cli(["java2lua", cls, "-o", out, "--quiet"])[0], 0)
        lua = lupa.LuaRuntime()
        for name in ("jvm.lua", "Mini.lua"):
            with open(os.path.join(out, name), encoding="utf-8") as fh:
                lua.execute(fh.read())
        mini = lua.globals().Mini
        self.assertEqual(mini.add(2, 3), 5)
        obj = mini.new(mini, 7)
        self.assertEqual(obj.twice(obj), 14)
        self.assertEqual(obj.label(obj, None), "none")
        self.assertEqual(obj.label(obj, "x"), "x7")

    def test_default_output_folder(self):
        cls = write_mini(self.tmp)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            code, _out, _err = run_cli(["java2lua", cls, "--quiet"])
            self.assertEqual(code, 0)
            self.assertTrue(os.path.isdir(os.path.join(self.tmp, "Mini_lua")))
        finally:
            os.chdir(cwd)


class LuaToJavaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mcporter_cli_")
        self.lua = os.path.join(self.tmp, "demo.lua")
        with open(self.lua, "w", encoding="utf-8") as fh:
            fh.write(DEMO_LUA)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_files_and_class_name(self):
        out = os.path.join(self.tmp, "java")
        code, stdout, stderr = run_cli(
            ["lua2java", self.lua, "-o", out, "--class-name", "Facts"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("lua2java:", stdout)
        for name in ("Facts.java", "LuaRuntime.java", "LuaTable.java",
                     "LuaFunction.java", "Cell.java", "LuaError.java",
                     "LuaCoroutine.java"):
            self.assertTrue(os.path.isfile(os.path.join(out, name)), name)
        with open(os.path.join(out, "Facts.java"), encoding="utf-8") as fh:
            java = fh.read()
        self.assertIn("class Facts", java)
        self.assertIn("public static Object[] chunk", java)
        self.assertIn("public static void main", java)
        self.assertIn("LuaRuntime", java)

    def test_package_option(self):
        out = os.path.join(self.tmp, "pkg")
        code, _stdout, stderr = run_cli(
            ["lua2java", self.lua, "-o", out, "--package", "com.example"])
        self.assertEqual(code, 0, stderr)
        with open(os.path.join(out, "Demo.java"), encoding="utf-8") as fh:
            self.assertIn("package com.example;", fh.read())

    def test_syntax_error_is_reported(self):
        bad = os.path.join(self.tmp, "bad.lua")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("local x = \n")
        code, _out, err = run_cli(["lua2java", bad, "-o", os.path.join(self.tmp, "b")])
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_compile_and_run(self):
        javac = l2j._find_tool("javac")
        java = l2j._find_tool("java")
        if not javac or not java:
            self.skipTest("no JDK available")
        out = os.path.join(self.tmp, "built")
        code, stdout, stderr = run_cli(
            ["lua2java", self.lua, "-o", out, "--class-name", "Facts", "--run"])
        self.assertEqual(code, 0, stderr + stdout)
        self.assertIn("facts 1,2,6,24,120", stdout)
        self.assertIn("javac: ok", stdout)

    def test_table_constructor_and_length_match_lua(self):
        if not l2j._find_tool("javac") or not l2j._find_tool("java"):
            self.skipTest("no JDK available")
        script = os.path.join(self.tmp, "tables.lua")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "local function f() return 7, nil, 9 end\n"
                'local a = {nil, 2}\nprint("#a", #a, a[1], a[2])\n'
                'local b = {1, nil, 3}\nprint("#b", #b, b[1], b[2], b[3])\n'
                'local c = {[1] = "x", "y"}\nprint("c", c[1])\n'
                'local d = {f()}\nprint("#d", #d, d[1], d[2], d[3])\n'
                'local e = {1, 2, nil, 4}\nprint("#e", #e, e[4])\n'
                'local g = {10, 20, 30}\ng[2] = nil\n'
                'print("g", #g, g[1], g[3])\n')
        out = os.path.join(self.tmp, "tables")
        code, stdout, stderr = run_cli(
            ["lua2java", script, "-o", out, "--class-name", "Tables", "--run"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("#a\t0\tnil\t2", stdout)
        self.assertIn("#b\t1\t1\tnil\t3", stdout)
        self.assertIn("c\ty", stdout)
        self.assertIn("#d\t1\t7\tnil\t9", stdout)
        self.assertIn("#e\t2\t4", stdout)
        self.assertIn("g\t1\t10\t30", stdout)

    def test_folder_input_and_alias(self):
        second = os.path.join(self.tmp, "other.lua")
        with open(second, "w", encoding="utf-8") as fh:
            fh.write('print("other")\n')
        out = os.path.join(self.tmp, "multi")
        code, _stdout, stderr = run_cli(["l2j", self.tmp, "-o", out, "--quiet"])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(os.path.isfile(os.path.join(out, "Demo.java")))
        self.assertTrue(os.path.isfile(os.path.join(out, "Other.java")))


class CliEdgeTest(unittest.TestCase):
    def test_no_command_prints_help(self):
        code, stdout, _stderr = run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("java2lua", stdout)
        self.assertIn("lua2java", stdout)

    def test_bad_lua_input(self):
        code, _out, err = run_cli(["lua2java", "/nonexistent/x.lua"])
        self.assertEqual(code, 2)
        self.assertIn("input not found", err)


if __name__ == "__main__":
    unittest.main()
