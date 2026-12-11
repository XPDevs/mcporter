"""Tests for the JVM bytecode -> Lua translator (`mcporter.j2l`).

The tests build *real* class files byte by byte (constant pool, methods, `Code`
attributes, exception tables, `BootstrapMethods`) so the translator is checked
against actual JVM input, not against mocks.  No network and no external tools
are required.

If the optional `lupa` package is installed the generated Lua is also executed
and compared with the expected Java result; otherwise those checks are skipped
and the structural checks still run.

Run with:

    python3 -m unittest tests.test_j2l -v
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcporter import j2l, luacheck  # noqa: E402

try:  # optional Lua interpreter (used only for the execution checks)
    import lupa  # type: ignore
except Exception:  # pragma: no cover - normal when lupa is not installed
    lupa = None


# ---------------------------------------------------------------------------
# A tiny class-file writer
# ---------------------------------------------------------------------------
class _Cp:
    """Constant pool writer.  Every entry is added once and cached by key."""

    def __init__(self):
        self.data = bytearray()
        self.count = 1
        self.cache: dict = {}

    def _add(self, key, raw: bytes, slots: int = 1) -> int:
        if key in self.cache:
            return self.cache[key]
        idx = self.count
        self.data += raw
        self.count += slots
        self.cache[key] = idx
        return idx

    def utf8(self, value: str) -> int:
        raw = value.encode("utf-8")
        return self._add(("u", value), b"\x01" + struct.pack(">H", len(raw)) + raw)

    def cls(self, name: str) -> int:
        return self._add(("c", name), b"\x07" + struct.pack(">H", self.utf8(name)))

    def string(self, value: str) -> int:
        return self._add(("s", value), b"\x08" + struct.pack(">H", self.utf8(value)))

    def integer(self, value: int) -> int:
        return self._add(("i", value), b"\x03" + struct.pack(">i", value))

    def nat(self, name: str, desc: str) -> int:
        return self._add(("n", name, desc),
                         b"\x0c" + struct.pack(">HH", self.utf8(name), self.utf8(desc)))

    def fieldref(self, owner: str, name: str, desc: str) -> int:
        return self._add(("f", owner, name, desc),
                         b"\x09" + struct.pack(">HH", self.cls(owner), self.nat(name, desc)))

    def methodref(self, owner: str, name: str, desc: str) -> int:
        return self._add(("m", owner, name, desc),
                         b"\x0a" + struct.pack(">HH", self.cls(owner), self.nat(name, desc)))

    def imethodref(self, owner: str, name: str, desc: str) -> int:
        return self._add(("im", owner, name, desc),
                         b"\x0b" + struct.pack(">HH", self.cls(owner), self.nat(name, desc)))

    def methodhandle(self, kind: int, ref: int) -> int:
        return self._add(("h", kind, ref),
                         b"\x0f" + bytes([kind]) + struct.pack(">H", ref))

    def methodtype(self, desc: str) -> int:
        return self._add(("t", desc), b"\x10" + struct.pack(">H", self.utf8(desc)))

    def indy(self, name: str, desc: str, bootstrap: int) -> int:
        return self._add(("d", name, desc, bootstrap),
                         b"\x12" + struct.pack(">HH", bootstrap, self.nat(name, desc)))


def _u2(value: int) -> bytes:
    return struct.pack(">H", value)


class _ClassBuilder:
    """Builds a single public class with plain fields and methods."""

    def __init__(self, name: str = "TestSubject", super_name: str = "java/lang/Object"):
        self.cp = _Cp()
        self.name = name
        self.super_name = super_name
        self.access = 0x0021
        self.this_idx = self.cp.cls(name)
        self.super_idx = self.cp.cls(super_name)
        self.code_name = self.cp.utf8("Code")
        self.source_attr = self.cp.utf8("SourceFile")
        self.source_file = self.cp.utf8(name + ".java")
        self.bootstrap_attr = self.cp.utf8("BootstrapMethods")
        self.fields: list[tuple[int, int, int]] = []
        self.methods: list[tuple] = []
        self.bootstrap_methods: list[tuple[int, list[int]]] = []

    def add_field(self, name: str, desc: str, access: int = 0x0008) -> int:
        ref = self.cp.fieldref(self.name, name, desc)
        self.fields.append((access, self.cp.utf8(name), self.cp.utf8(desc)))
        return ref

    def add_method(self, name: str, desc: str, code: bytes = b"",
                   access: int = 0x0009, max_stack: int = 8, max_locals: int = 8,
                   exceptions: tuple = ()) -> "_ClassBuilder":
        self.methods.append((access, self.cp.utf8(name), self.cp.utf8(desc),
                             code, max_stack, max_locals, exceptions))
        return self

    def bootstrap(self, ref: int, args: list[int]) -> int:
        self.bootstrap_methods.append((ref, args))
        return len(self.bootstrap_methods) - 1

    def build(self) -> bytes:
        # constant pool must be complete before it is serialised
        assert len(self.cp.data) > 0
        out = bytearray(b"\xca\xfe\xba\xbe")
        out += struct.pack(">HH", 0, 52)
        out += _u2(self.cp.count)
        out += self.cp.data
        out += struct.pack(">HHH", self.access, self.this_idx, self.super_idx)
        out += _u2(0)                      # interfaces
        out += _u2(len(self.fields))
        for access, name_idx, desc_idx in self.fields:
            out += struct.pack(">HHHH", access, name_idx, desc_idx, 0)
        out += _u2(len(self.methods))
        for access, name_idx, desc_idx, code, max_stack, max_locals, exceptions in self.methods:
            if not code:
                out += struct.pack(">HHHH", access, name_idx, desc_idx, 0)
                continue
            attr = struct.pack(">HHI", max_stack, max_locals, len(code)) + code
            attr += _u2(len(exceptions))
            for start, end, handler, ctype in exceptions:
                attr += struct.pack(">HHHH", start, end, handler, ctype)
            attr += _u2(0)                 # code attributes
            out += struct.pack(">HHHH", access, name_idx, desc_idx, 1)   # one attribute
            out += struct.pack(">HI", self.code_name, len(attr))
            out += attr
        attrs = bytearray()
        attrs += struct.pack(">HI", self.source_attr, 2)
        attrs += _u2(self.source_file)
        if self.bootstrap_methods:
            payload = bytearray(_u2(len(self.bootstrap_methods)))
            for ref, args in self.bootstrap_methods:
                payload += _u2(ref) + _u2(len(args))
                for arg in args:
                    payload += _u2(arg)
            attrs += struct.pack(">HI", self.bootstrap_attr, len(payload))
            attrs += payload
        out += _u2(1 if not self.bootstrap_methods else 2)
        out += attrs
        return bytes(out)


# ---------------------------------------------------------------------------
# The fixture class
# ---------------------------------------------------------------------------
def _make_class() -> bytes:
    b = _ClassBuilder("TestSubject")
    obj_init = b.cp.methodref("java/lang/Object", "<init>", "()V")
    value_field = b.add_field("value", "I", 0x0001)
    counter_field = b.add_field("counter", "I", 0x0008)
    get_ref = b.cp.methodref("TestSubject", "get", "()I")
    isbig_ref = b.cp.methodref("TestSubject", "isBig", "(I)Z")

    # <init>(I)V
    code = (b"\x2a\xb7" + _u2(obj_init) + b"\x2a\x1b\xb5" + _u2(value_field) + b"\xb1")
    b.add_method("<init>", "(I)V", code, access=0x0001, max_stack=2, max_locals=2)

    # int add(int,int)
    b.add_method("add", "(II)I", bytes.fromhex("1a 1b 60 ac"), max_stack=2, max_locals=2)

    # int classify(int): -1 / 0 / 1 with a forward branch
    b.add_method("classify", "(I)I",
                 bytes.fromhex("1a 9c 00 07 02 ac 00 00 1a 9a 00 07 03 ac 00 00 04 ac"),
                 max_stack=1, max_locals=1)

    # int sumTo(int): while loop
    b.add_method("sumTo", "(I)I",
                 bytes.fromhex("03 3c 04 3d 1c 1a a3 00 0d 1b 1c 60 3c 84 02 01 "
                               "a7 ff f4 1b ac"),
                 max_stack=2, max_locals=3)

    # int sum(int[]): 0-based JVM array
    b.add_method("sum", "([I)I",
                 bytes.fromhex("03 3c 03 3d 1c 2a be a2 00 0f 1b 2a 1c 2e 60 3c "
                               "84 02 01 a7 ff f1 1b ac"),
                 max_stack=2, max_locals=3)

    # int[] make(): newarray + element stores
    b.add_method("make", "()[I",
                 bytes.fromhex("06 bc 0a 4b 2a 03 04 4f 2a 04 05 4f 2a 05 06 4f "
                               "2a b0"),
                 max_stack=3, max_locals=1)

    # int bump(): static field get/put
    b.add_method("bump", "()I",
                 b"\xb2" + _u2(counter_field) + b"\x04\x60"
                 b"\xb3" + _u2(counter_field) + b"\xb2" + _u2(counter_field) + b"\xac",
                 max_stack=2, max_locals=0)

    # int get(): instance field
    b.add_method("get", "()I", b"\x2a\xb4" + _u2(value_field) + b"\xac",
                 access=0x0001, max_stack=1, max_locals=1)

    # String greet(String): StringBuilder
    sb_class = b.cp.cls("java/lang/StringBuilder")
    sb_init = b.cp.methodref("java/lang/StringBuilder", "<init>", "()V")
    sb_append = b.cp.methodref("java/lang/StringBuilder", "append",
                               "(Ljava/lang/String;)Ljava/lang/StringBuilder;")
    sb_tostring = b.cp.methodref("java/lang/StringBuilder", "toString",
                                 "()Ljava/lang/String;")
    hi = b.cp.string("hi ")
    code = (b"\xbb" + _u2(sb_class) + b"\x59\xb7" + _u2(sb_init)
            + b"\x12" + bytes([hi]) + b"\xb6" + _u2(sb_append)
            + b"\x2a\xb6" + _u2(sb_append)
            + b"\xb6" + _u2(sb_tostring) + b"\xb0")
    b.add_method("greet", "(Ljava/lang/String;)Ljava/lang/String;", code,
                 max_stack=2, max_locals=1)

    # int sw(int): tableswitch with returns in every case
    sw = (bytes.fromhex("1a aa 00 00")
          + struct.pack(">iiiii", 29, 1, 2, 23, 26)
          + bytes.fromhex("10 0a ac 10 14 ac 03 ac"))
    b.add_method("sw", "(I)I", sw, max_stack=1, max_locals=1)

    # int call(TestSubject): invokevirtual
    b.add_method("call", "(LTestSubject;)I",
                 b"\x2a\xb6" + _u2(get_ref) + b"\xac", max_stack=1, max_locals=1)

    # int div(int): try/catch (exception table)
    arith = b.cp.cls("java/lang/ArithmeticException")
    b.add_method("div", "(I)I", bytes.fromhex("10 0a 1a 6c ac 4c 02 ac"),
                 max_stack=2, max_locals=2, exceptions=((0, 5, 5, arith),))

    # int apply(int): invokedynamic lambda
    impl = b.cp.methodref("TestSubject", "lambda$1", "(I)I")
    handle = b.cp.methodhandle(6, impl)
    sam = b.cp.methodtype("(I)I")
    factory = b.cp.methodref(
        "java/lang/invoke/LambdaMetafactory", "metafactory",
        "(Ljava/lang/invoke/MethodHandles$Lookup;Ljava/lang/String;"
        "Ljava/lang/invoke/MethodType;Ljava/lang/invoke/MethodType;"
        "Ljava/lang/invoke/MethodHandle;Ljava/lang/invoke/MethodType;)"
        "Ljava/lang/invoke/CallSite;")
    bsm = b.bootstrap(b.cp.methodhandle(6, factory), [sam, handle, sam])
    indy = b.cp.indy("applyAsInt", "()Ljava/util/function/IntUnaryOperator;", bsm)
    apply_as_int = b.cp.imethodref("java/util/function/IntUnaryOperator",
                                   "applyAsInt", "(I)I")
    code = (b"\xba" + _u2(indy) + b"\x00\x00" + b"\x4c"
            + b"\x2b\x1a" + b"\xb9" + _u2(apply_as_int) + b"\x01\x00" + b"\xac")
    b.add_method("apply", "(I)I", code, max_stack=2, max_locals=2)
    b.add_method("lambda$1", "(I)I", bytes.fromhex("1a 06 68 04 60 ac"),
                 max_stack=2, max_locals=1)

    # int pick(int): ternary; one value crosses a block boundary
    b.add_method("pick", "(I)I", bytes.fromhex("1a 9e 00 07 04 a7 00 05 05 00 ac"),
                 max_stack=1, max_locals=1)

    # int loop(): irreducible CFG (two-entry cycle) -> dispatch machine
    b.add_method("loop", "()I",
                 bytes.fromhex("03 3c 03 3d 1c 99 00 09 84 01 01 a7 00 07 "
                               "05 3c 00 00 84 02 01 1c 10 03 a1 ff f0 1b ac"),
                 max_stack=2, max_locals=3)

    # boolean isBig(int) / int boolBranch(int): booleans are Lua booleans
    b.add_method("isBig", "(I)Z", bytes.fromhex("1a 10 0a a3 00 06 03 ac 00 04 ac"),
                 max_stack=2, max_locals=1)
    b.add_method("boolBranch", "(I)I",
                 b"\x1a\xb8" + _u2(isbig_ref) + bytes.fromhex("99 00 07 04 ac 00 00 03 ac"),
                 max_stack=1, max_locals=1)

    # int max2(int,int): static JDK intrinsic
    math_max = b.cp.methodref("java/lang/Math", "max", "(II)I")
    b.add_method("max2", "(II)I",
                 b"\x1a\x1b\xb8" + _u2(math_max) + b"\xac", max_stack=2, max_locals=2)

    # int twice(int) / int twice(int,int): Java overloads share one Lua name
    b.add_method("twice", "(I)I", bytes.fromhex("1a 05 68 ac"), max_stack=2, max_locals=1)
    b.add_method("twice", "(II)I", bytes.fromhex("1a 1b 60 05 68 ac"),
                 max_stack=2, max_locals=2)
    return b.build()


MODE_STRUCTURED = "structured"
MODE_PICK = "runtime"
MODE_LOOP = "machine"


class TranslatorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = _make_class()
        cls.stats = j2l.J2LStats()
        cls.files = j2l.translate_classes([("TestSubject.class", cls.data)], cls.stats)
        cls.source = cls.files["logic/TestSubject.lua"]
        cls.tmp = tempfile.mkdtemp(prefix="mcporter_j2l_")
        cls.path = os.path.join(cls.tmp, "TestSubject.lua")
        with open(cls.path, "w", encoding="utf-8") as fh:
            fh.write(cls.source)
        cls.runtime_path = os.path.join(cls.tmp, "jvm.lua")
        with open(cls.runtime_path, "w", encoding="utf-8") as fh:
            fh.write(cls.files["logic/jvm.lua"])

    @classmethod
    def tearDownClass(cls):
        import shutil

        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- structural checks --------------------------------------------------
    def test_files_generated(self):
        self.assertIn("logic/TestSubject.lua", self.files)
        self.assertIn("logic/jvm.lua", self.files)

    def test_every_file_is_valid_lua(self):
        for name, src in self.files.items():
            self.assertEqual(luacheck.check_source(src), [], name)

    def test_jvm_runtime_is_valid_lua_51(self):
        src = self.files["logic/jvm.lua"]
        self.assertEqual(luacheck.check_source(src), [])
        self.assertNotIn("//", src)
        self.assertNotIn("\ngoto ", src)
        for helper in ("intdiv", "intrem", "lshift", "urshift", "newarray",
                       "arraylen", "static", "construct", "register", "is_true"):
            self.assertIn(f"function jvm.{helper}", src)

    def test_class_module_reuses_the_shared_runtime(self):
        # The runtime is emitted once (logic/jvm.lua); a class module only
        # fetches it.  Inlining it per class turned a 660 KB jar into 5.5 MB.
        self.assertNotIn("function jvm.", self.source)
        self.assertIn('rawget(_G, "__mcporter_jvm")', self.source)
        self.assertIn("pcall(require, \"logic.jvm\")", self.source)

    def test_class_module_shape(self):
        self.assertIn("local TestSubject = {}", self.source)
        self.assertIn('TestSubject.__type = "TestSubject"', self.source)
        self.assertIn("function TestSubject.__init(self, v1)", self.source)
        self.assertIn("function TestSubject:new(...)", self.source)
        self.assertIn("function TestSubject.add(v0, v1)", self.source)
        self.assertIn("function TestSubject:get()", self.source)
        self.assertIn("return TestSubject", self.source)
        self.assertIn('jvm.register("TestSubject", TestSubject, "java.lang.Object")',
                      self.source)

    def test_structured_control_flow_is_recovered(self):
        # sumTo must be a real loop, not a comment or a dispatch machine
        start = self.source.index("function TestSubject.sumTo(")
        body = self.source[start:self.source.index("function TestSubject.sum(", start)]
        self.assertIn("while true do", body)
        self.assertIn("break", body)
        self.assertNotIn("__pc", body)
        # classify must be a structured if/else
        start = self.source.index("function TestSubject.classify")
        body = self.source[start:self.source.index("function TestSubject.sumTo(", start)]
        self.assertTrue("if " in body and "else" in body, body)
        self.assertIn("return", body)

    def test_switch_is_structured(self):
        start = self.source.index("function TestSubject.sw")
        body = self.source[start:self.source.index("function TestSubject.call", start)]
        self.assertIn("elseif", body)
        self.assertIn("== 2", body)

    def test_arrays_use_explicit_length(self):
        self.assertIn("jvm.arraylen", self.source)
        self.assertIn("jvm.newarray(3, 0)", self.source)

    def test_booleans_use_is_true(self):
        self.assertIn("jvm.is_true", self.source)

    def test_try_catch_uses_pcall(self):
        self.assertIn("pcall", self.source)
        self.assertIn("error(", self.source)

    def test_lambda_is_a_closure(self):
        self.assertIn("function(a1)", self.source)
        self.assertIn("TestSubject.lambda_1", self.source)

    def test_ternary_falls_back_to_runtime_stack(self):
        start = self.source.index("function TestSubject.pick")
        body = self.source[start:self.source.index("function TestSubject.loop", start)]
        self.assertIn("__st", body)
        self.assertIn("__sp", body)

    def test_irreducible_graph_uses_dispatch_machine(self):
        start = self.source.index("function TestSubject.loop")
        body = self.source[start:self.source.index("function TestSubject.isBig", start)]
        self.assertIn("__pc", body)
        self.assertIn("while true do", body)

    def test_overloads_dispatch_on_arity(self):
        self.assertIn("function TestSubject.twice(...)", self.source)
        self.assertIn("TestSubject.twice_1", self.source)
        self.assertIn("TestSubject.twice_2", self.source)
        self.assertIn('local n = select("#", ...)', self.source)

    def test_stats_are_reported(self):
        self.assertEqual(self.stats.classes, 1)
        self.assertGreaterEqual(self.stats.methods, 17)
        self.assertEqual(self.stats.translated_methods, self.stats.methods)
        self.assertEqual(self.stats.unsupported, {})
        self.assertGreater(self.stats.instructions, 60)
        self.assertEqual(self.stats.instructions, self.stats.translated_instructions)

    def test_garbage_input_never_raises(self):
        stats = j2l.J2LStats()
        cases = [
            ("empty.class", b""),
            ("magic.class", b"\xca\xfe\xba\xbe"),
            ("trunc.class", self.data[: len(self.data) // 2]),
            ("junk.class", bytes(range(256))),
        ]
        files = j2l.translate_classes(cases, stats)
        self.assertIsInstance(files, dict)
        self.assertEqual(stats.classes, 0)

    def test_truncated_bytecode_is_reported_not_crashed(self):
        # valid class header, Code attribute with a truncated instruction stream
        data = bytearray(_make_class())
        idx = data.find(b"add")
        self.assertGreater(idx, 0)
        # corrupt the method body of `add` by cutting the class short
        broken = bytes(data[: len(data) - 8])
        files = j2l.translate_classes([("broken.class", broken)])
        self.assertIsInstance(files, dict)

    # -- execution checks (need an optional Lua interpreter) ----------------
    def _module(self):
        if lupa is None:
            self.skipTest("lupa is not installed; Lua execution checks skipped")
        lua = lupa.LuaRuntime()
        loader = lua.eval("function(p) return dofile(p) end")
        return lua, loader(self.path)

    def test_run_arithmetic(self):
        _lua, m = self._module()
        self.assertEqual(m.add(2, 3), 5)
        self.assertEqual(m.max2(4, 9), 9)

    def test_run_branches(self):
        _lua, m = self._module()
        self.assertEqual(m.classify(-3), -1)
        self.assertEqual(m.classify(0), 0)
        self.assertEqual(m.classify(8), 1)
        self.assertEqual(m.boolBranch(12), 1)
        self.assertEqual(m.boolBranch(2), 0)

    def test_run_loops(self):
        _lua, m = self._module()
        self.assertEqual(m.sumTo(10), 55)
        self.assertEqual(m.loop(), 4)

    def test_run_arrays(self):
        lua, m = self._module()
        arr = lua.eval("function() return {n = 3, [0] = 1, [1] = 2, [2] = 3} end")()
        self.assertEqual(m.sum(arr), 6)
        made = m.make()
        self.assertEqual(made.n, 3)
        self.assertEqual(made[2], 3)
        self.assertEqual(m.sum(made), 6)

    def test_run_overloads(self):
        _lua, m = self._module()
        self.assertEqual(m.twice(4), 8)
        self.assertEqual(m.twice(4, 6), 20)

    def test_run_fields_and_objects(self):
        _lua, m = self._module()
        self.assertEqual(m.bump(), 1)
        self.assertEqual(m.bump(), 2)
        obj = m.new(m, 7)
        self.assertEqual(obj.value, 7)
        self.assertEqual(obj.get(obj), 7)
        self.assertEqual(m.call(obj), 7)

    def test_run_strings(self):
        _lua, m = self._module()
        self.assertEqual(m.greet("bob"), "hi bob")

    def test_run_switch(self):
        _lua, m = self._module()
        self.assertEqual(m.sw(1), 10)
        self.assertEqual(m.sw(2), 20)
        self.assertEqual(m.sw(7), 0)

    def test_run_exception_handler(self):
        _lua, m = self._module()
        self.assertEqual(m.div(0), -1)
        self.assertEqual(m.div(2), 5)

    def test_run_lambda(self):
        _lua, m = self._module()
        self.assertEqual(m.apply(4), 13)

    def test_run_ternary_fallback(self):
        _lua, m = self._module()
        self.assertEqual(m.pick(1), 1)
        self.assertEqual(m.pick(-1), 2)

    def test_runtime_module_loads(self):
        if lupa is None:
            self.skipTest("lupa is not installed")
        lua = lupa.LuaRuntime()
        load = lua.eval("function(p) return dofile(p) end")
        mod = load(self.runtime_path)
        self.assertEqual(mod.intdiv(7, 2), 3)
        self.assertEqual(mod.intdiv(-7, 2), -3)
        self.assertEqual(mod.intrem(-7, 2), -1)
        self.assertEqual(mod.i2b(200), -56)
        self.assertEqual(mod.lshift(1, 31), -2147483648)
        self.assertEqual(mod.urshift(-1, 28), 15)
        self.assertEqual(mod.band(12, 10), 8)
        self.assertEqual(mod.iadd(2147483647, 1), -2147483648)
        self.assertEqual(mod.imul(123456789, 987654321), -67153019)


class InheritanceTest(unittest.TestCase):
    """`new` allocates, `super(...)` initialises the same object.

    A class with one constructor used to inline the constructor into `new`,
    while `jvm.super_init` looked for `__init`; the child's inherited fields
    were then never set.  This builds Base/Child by hand and checks the JVM
    result (42 / 20 / 22) from the generated Lua.
    """

    def setUp(self):
        base = _ClassBuilder("Base")
        obj_init = base.cp.methodref("java/lang/Object", "<init>", "()V")
        x_field = base.add_field("x", "I", 0x0001)
        base.add_method("<init>", "(I)V",
                        b"\x2a\xb7" + _u2(obj_init) + b"\x2a\x1b\xb5"
                        + _u2(x_field) + b"\xb1",
                        access=0x0001, max_stack=2, max_locals=2)
        base.add_method("getX", "()I", b"\x2a\xb4" + _u2(x_field) + b"\xac",
                        access=0x0001, max_stack=1, max_locals=1)

        child = _ClassBuilder("Child", super_name="Base")
        base_init = child.cp.methodref("Base", "<init>", "(I)V")
        y_field = child.add_field("y", "I", 0x0002)
        child.add_method("<init>", "(II)V",
                         b"\x2a\x1b\xb7" + _u2(base_init)
                         + b"\x2a\x1c\xb5" + _u2(y_field) + b"\xb1",
                         access=0x0001, max_stack=3, max_locals=3)
        getx = child.cp.methodref("Child", "getX", "()I")
        child.add_method("sum", "()I",
                         b"\x2a\xb6" + _u2(getx) + b"\x2a\xb4" + _u2(y_field)
                         + b"\x60\xac",
                         access=0x0001, max_stack=2, max_locals=1)

        self.files = j2l.translate_classes([
            ("Base.class", base.build()), ("Child.class", child.build())])
        self.child_source = self.files["logic/Child.lua"]
        self.tmp = tempfile.mkdtemp(prefix="mcporter_super_")
        for name in ("jvm.lua", "Base.lua", "Child.lua"):
            key = "logic/" + name
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as fh:
                fh.write(self.files[key])

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_constructor_is_init_plus_new(self):
        self.assertIn("function Child.__init(self, v1, v2)", self.child_source)
        self.assertIn('jvm.super_init(self, "Base", v1)', self.child_source)
        self.assertIn("function Child:new(...)", self.child_source)
        self.assertIn("jvm.call_init(Child, self, ...)", self.child_source)

    def test_inherited_field_is_initialised(self):
        if lupa is None:
            self.skipTest("lupa is not installed")
        lua = lupa.LuaRuntime()
        for name in ("jvm.lua", "Base.lua", "Child.lua"):
            with open(os.path.join(self.tmp, name), encoding="utf-8") as fh:
                lua.execute(fh.read())
        child = lua.globals().Child
        obj = child.new(child, 20, 22)
        self.assertEqual(obj.getX(obj), 20)
        self.assertEqual(obj.sum(obj), 42)


class IntSemanticsTest(unittest.TestCase):
    """32-bit int overflow and Java `char` arithmetic.

    Java ints wrap at 32 bits and a `char` is a number.  Both are easy to get
    wrong when the target language has only doubles and no char type, and both
    show up in real code (String.hashCode is 31 * h + c).
    """

    def setUp(self):
        b = _ClassBuilder("IntSemantics")
        # int mul(int a, int b) { return a * b; }
        b.add_method("mul", "(II)I", bytes.fromhex("1a 1b 68 ac"),
                     max_stack=2, max_locals=2)
        # int hash(int h, char c) { return 31 * h + c; }
        b.add_method("hash", "(IC)I", bytes.fromhex("1a 10 1f 68 1b 60 ac"),
                     max_stack=2, max_locals=2)
        self.files = j2l.translate_classes([("IntSemantics.class", b.build())])
        self.source = self.files["logic/IntSemantics.lua"]
        self.tmp = tempfile.mkdtemp(prefix="mcporter_int_")
        self.runtime_path = os.path.join(self.tmp, "jvm.lua")
        self.class_path = os.path.join(self.tmp, "IntSemantics.lua")
        with open(self.runtime_path, "w", encoding="utf-8") as fh:
            fh.write(self.files["logic/jvm.lua"])
        with open(self.class_path, "w", encoding="utf-8") as fh:
            fh.write(self.source)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_int_ops_go_through_wrapping_helpers(self):
        self.assertEqual(luacheck.check_source(self.source), [])
        self.assertIn("jvm.imul", self.source)
        self.assertIn("jvm.iadd", self.source)
        self.assertIn("function jvm.toint", self.files["logic/jvm.lua"])

    def test_overflow_and_char_match_the_jvm(self):
        if lupa is None:
            self.skipTest("lupa is not installed")
        lua = lupa.LuaRuntime()
        lua.execute(open(self.runtime_path, encoding="utf-8").read())
        mod = lua.execute(open(self.class_path, encoding="utf-8").read())
        # 123456789 * 987654321 in Java is -67153019
        self.assertEqual(mod.mul(123456789, 987654321), -67153019)
        self.assertEqual(mod.mul(-2000000000, 3), -1705032704)
        # "A".charAt(0) is the number 65; 31 * 123456789 + 'a' is -467806740
        self.assertEqual(mod.hash(123456789, "a"), -467806740)


if __name__ == "__main__":
    unittest.main()
