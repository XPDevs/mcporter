# mcporter

**Translate Minecraft: Java Edition mods into playable [Luanti](https://www.luanti.org/) mods — and translate Java bytecode into Lua, or Lua source into Java, in both directions — from scratch, in pure Python, with zero dependencies.**

`mcporter` reads any Minecraft Java mod (Fabric, Quilt, Forge, NeoForge, legacy
Forge, LiteLoader, datapacks, resource packs and Bedrock packs). It figures out
what it contains, and writes out a Luanti mod targeting the game you actually
have installed (VoxeLibre / MineClone or Minetest Game).

It is a **best-effort static translator**, not magic: everything that can be
recovered from *data* (blocks, items, recipes, textures, models, sounds,
translations, loot) is ported automatically, and everything that needs the
Java runtime (entities, GUIs, networking, rendering, mixins) is **reported**
with a confidence rating so a human can finish the job. On top of that it
**translates the mod's own Java classes into Lua**, so you can see and reuse
the original logic. See [What gets ported](#what-gets-ported).

The same translator also works as a **standalone Java ↔ Lua tool for any
code**, not only Minecraft mods:

```bash
python3 translate.py java2lua SomeClass.class -o out/       # JVM bytecode -> Lua
python3 translate.py lua2java script.lua -o out/ --run      # Lua source  -> Java
```

See [The Java ↔ Lua translator](#the-java--lua-translator).

> **WARNING. READ BEFORE YOU SHARE ANYTHING**
>
> `mcporter` is a **personal conversion tool**. A converted/ported mod is a
> **derivative work** of the original mod, and it usually contains the original
> author's textures, models, sounds, code, names and other creative work.
>
> **Do NOT publish, upload, redistribute or share a converted mod unless the
> original author has clearly given permission for it to be redistributed
> (including in converted/ported form).** Always read and follow the original
> mod's license and the author's stated rules. Many licenses (and Mojang's own
> asset rules) forbid redistribution, and some forbid derivative works
> entirely. When in doubt, **ask the original author first** and keep your
> conversion private. See [Legal, licensing & liability](#legal-licensing--liability)
> below.

---

## Features

- **Automatic mod identification.** No hard-coded mod list. Reads
  `fabric.mod.json`, `quilt.mod.json`, `META-INF/neoforge.mods.toml`,
  `META-INF/mods.toml`, `mcmod.info`, `litemod.json`, `manifest.json` and
  `pack.mcmeta`, including nested/`src/main/resources` source trees.
- **Most Minecraft versions & loaders.** Fabric, Quilt, Forge, NeoForge,
  legacy Forge (1.12 and older), LiteLoader, datapacks, resource packs and
  Bedrock packs, from a compiled `.jar`/`.zip` **or** an unpacked source tree.
- **Blocks & items.** Discovered from `assets/` (language keys, blockstates,
  models) *and* from the compiled bytecode, then registered as
  `core.register_node` / `core.register_craftitem`, including tools and food.
- **Recipes.** Crafting (shaped/shapeless), cooking/smelting and stonecutting,
  translated to `core.register_craft` against a Minecraft→Luanti id map. A
  recipe that needs an item from another mod is skipped and counted, so the
  mod never references an id that does not exist.
- **Textures, models & sounds.** Copied and remapped; missing textures become
  generated placeholders so the mod never crashes.
- **Loot tables.** Block drops folded into node drop tables.
- **Translations.** Every shipped locale becomes a Luanti `locale/*.tr`.
- **Java → Lua translator.** A full JVM class-file parser and bytecode
  decoder, CFG builder and control-flow structurer. It emits real `if` /
  `while` / `switch` Lua where the shape is provable, a correct state machine
  where it is not, plus **one** `logic/jvm.lua` with the JVM semantics the code
  needs (0-based bounds-checked arrays, integer division, `StringBuilder`,
  boxing, `try/catch`, lambdas). Every class module loads that shared table, so
  a 657 KB jar (385 classes) becomes 4.0 MB, not 5.4 MB with the runtime copied
  into every file.
- **Lua → Java translator.** A full Lua 5.1–5.4 lexer and parser and an
  emitter that produces self-contained Java 8 sources with Lua semantics
  (`Cell`-boxed locals so closures share upvalues, `Object[]` multiple returns,
  metatables, a Lua pattern engine, `goto` state machines). Compile and run it
  with one flag.
- **One CLI for both directions.** `translate.py` converts a `.class`, a jar,
  a folder of classes, a `.lua` file or a whole folder of Lua — not just the
  shapes the test-suite uses.
- **Targets your installed game.** Detects VoxeLibre / MineClone / Minetest
  Game on Linux, macOS and Windows (including Flatpak and Snap) and adapts the
  generated ids and dependencies.
- **Batch mode.** Point it at a folder of mods and it converts them all.
- **One folder per mod.** The output folder is named after the mod.
- **A report for every port.** `TRANSLATION_REPORT.md` plus machine-readable
  `.mcporter_report.json`, including a translation score and the list of Java
  systems that still need manual work.

## Requirements

- **Python 3.10 or newer.** That is the only requirement. The standard library
  is used for everything (zip access, PNG decode/encode, class-file parsing,
  JSON/TOML parsing, Lua generation).
- Optionally, a Minecraft `client.jar` to copy vanilla textures/models that a
  mod references but does not ship. The tool looks for
  `./minecraft/client.jar`, then the `MC_CLIENT_JAR` environment variable, then
  falls back to placeholders.
- Luanti is only needed to *play* the output, not to convert.
- A **JDK** (`javac` / `java`) is optional and only used by
  `translate.py lua2java --compile` / `--run`. A **Lua interpreter** (Lua 5.1 –
  5.5, or the `lupa` Python package) is optional and only used to run the
  translated Lua in the tests.

## Install / run

There is nothing to install; clone and run.

```bash
git clone https://github.com/XPDevs/mcporter.git
cd mcporter

# Linux / macOS
./run.sh /path/to/SomeMod.jar

# Windows
run.bat "C:\path\to\SomeMod.jar"
```

Or call the CLI directly:

```bash
python3 port.py /path/to/SomeMod.jar
```

Run it with **no arguments** and it will ask you for the mod path and, when it
cannot decide, which installed game to target:

```bash
./run.sh
# Enter the path to a Minecraft mod (.jar, .zip, .litemod, or a folder):
```

You can also install it as a console command:

```bash
pip install .
mcporter /path/to/SomeMod.jar
```

## Usage

```
mcporter <input...> [options]

  input                 a mod .jar/.zip/.litemod, an extracted dir, a source
                        tree, or a folder full of mods (batch mode)

  -o, --out DIR         output directory
                        (default: a folder named after the mod, in the cwd)
  --game PROFILE        auto | voxelibre | mtg        (default: auto)
  --game-path DIR       extra directory to search for installed Luanti games
  --vanilla PATH        a Minecraft client.jar for vanilla assets
  --no-logic            skip the Java bytecode -> Lua translation pass
  --install             copy the finished mod into the detected Luanti mods/
  -y, --yes             non-interactive; never prompt
  --json                print the JSON report(s) to stdout
  --quiet               suppress progress output
  --version             print the version and exit
```

### Examples

```bash
# Convert one mod; output goes to ./SomeMod/
./run.sh ~/Downloads/SomeMod.jar

# Target VoxeLibre explicitly and install it into your Luanti mods/ folder
./run.sh ~/Downloads/SomeMod.jar --game voxelibre --install

# Convert an entire folder of mods at once
./run.sh ~/.minecraft/mods

# Convert an unpacked Gradle source tree (no jar needed)
./run.sh ~/dev/MyMod

# Skip the experimental Java->Lua pass
./run.sh SomeMod.zip --no-logic

# Machine-readable output for scripting
./run.sh SomeMod.jar --json --quiet

# Non-interactive / CI
./run.sh SomeMod.jar -y --game mtg
```

### Translating plain Java and Lua

`translate.py` is the standalone tool. It does not care about Minecraft: any
class file or any Lua script is a valid input.

```
mcporter translate java2lua <input...> [options]
  input                 a .class file, a .jar/.zip, or a folder of classes

  -o, --out DIR         output folder (default: <input>_lua, in the cwd)
  --check               run the built-in Lua syntax check on every output file
  --strict              exit non-zero when an opcode could not be translated
  --max-classes N       stop after N classes (default: 6000)
  --json                print a machine-readable summary
  --quiet               print errors only

mcporter translate lua2java <input...> [options]
  input                 a .lua file or a folder of Lua files

  -o, --out DIR         output folder (default: <input>_java, in the cwd)
  --class-name NAME     Java class name for a single input file
  --package PKG         Java package for the classes and the runtime
  --compile             compile the generated Java with javac
  --run                 compile and run the generated program
  --strict              exit non-zero when a lossy conversion is reported
  --json                print a machine-readable summary
  --quiet               print errors only
```

`j2l` and `l2j` are accepted as short aliases for the two subcommands.

```bash
# one compiled class -> Demo.lua + jvm.lua + init.lua
python3 translate.py java2lua build/classes/Demo.class

# every class inside a mod jar, with a syntax check
python3 translate.py java2lua ~/mods/SomeMod.jar --check

# a whole folder of classes
python3 translate.py java2lua build/classes -o my_lua

# one Lua script -> Java 8 sources, then compile and run
python3 translate.py lua2java tools/build.lua --run

# a folder of Lua, in a Java package, compiled only
python3 translate.py lua2java scripts/ -o out/java --package com.example --compile
```

Once converted, drop the output folder into your Luanti world's `worldmods/`
(or the global `mods/`) directory and enable it, or let `--install` do it.

## What gets ported

| Minecraft content                | Luanti result                                   |
| -------------------------------- | ----------------------------------------------- |
| Blocks                           | `register_node` (with node boxes/collision)     |
| Items                            | `register_craftitem`                            |
| Tools & armour                   | `register_tool` / `register_craftitem`          |
| Food                             | craftitem with `on_use` groups                  |
| Crafting / cooking / stonecut    | `register_craft` recipes                        |
| Block loot tables                | node `drop` tables                              |
| Textures / models                | copied + remapped (placeholders if missing)     |
| Sounds                           | copied into `sounds/`                           |
| `lang/*.json`                    | `locale/*.tr`                                   |
| Java classes                     | `logic/*.lua` + `logic/jvm.lua` bytecode translation |
| Machine recipes                  | reported with counts (Luanti has no machine)    |

A recipe is only written when every id can exist in the ported mod: vanilla
ids are mapped to the target game, and a recipe that needs another Minecraft
mod's item is skipped and counted in the report. Recipe types Luanti has no
station for (Create's `crushing`, `milling`, `pressing`, ...) are listed in the
report too, so nothing disappears silently.

### Checked against a real mod

Create 1.20.1-6.0.8 (19 MB jar, Forge) ports in about 23 seconds:

| result | value |
| --- | --- |
| blocks / items / tools / food | 644 / 134 / 9 / 9 |
| recipes written | 563 |
| recipes skipped (other mods, unknown tags) | 790, with reasons in the report |
| textures written / placeholders | 528 / 23 |
| Java classes translated | 2,687 (23,552 methods), 2,613 Lua files, 42 MB |
| Lua syntax check | passed |
| loads in a Luanti API stub | 644 nodes, 143 items, 563 crafts, no errors |

The mod is a static content port: Create's kinetic machines, contraptions and
GUIs stay in the manual-work list, as the report says.

## What is *reported* rather than ported

Static analysis cannot run Java, so these are listed in the report with a
confidence rating and a reason. They are the manual work:

- custom entities, mob AI, projectiles;
- GUIs / screens / containers;
- networking / packets;
- client-side rendering, particles, shaders;
- mixins and bytecode manipulation;
- complex redstone and tick logic;
- datapack worldgen / structures.

## The Java ↔ Lua translator

Two real translators, one command. Neither side is reduced to a common sub-set:
each keeps the semantics of its own language and maps them onto the other, so
the result actually runs.

### Java → Lua

Input: a `.class` file, a `.jar`/`.zip` (all classes inside), or a folder of
classes. Output: one readable Lua module per class, a single `jvm.lua` (the
shared runtime, about 21 KB, loaded once) and `init.lua` (a loader that works
as a Luanti `init.lua` or with plain `dofile`). A class module carries no copy
of the runtime: it fetches `_G.__mcporter_jvm` and can fall back to the host
loader, `require("logic.jvm")`, or the `jvm.lua` next to itself.

| Stage | What happens |
| --- | --- |
| Class file | Constant pool (including `MethodHandle`, `Dynamic`, `InvokeDynamic`, `BootstrapMethods`), fields, methods, `Code`, exception table, line numbers |
| Bytecode | Complete decoder: every opcode, `wide`, `tableswitch`/`lookupswitch`, `multianewarray`, `invokedynamic`, `jsr`/`ret` |
| Values | A precedented expression IR, so the output reads `v1 + v2 * 2`, not `((v1) + ((v2) * (2)))` |
| Control flow | CFG → dominators and post-dominators → `if`/`elseif`/`else`, `while`, `repeat`, `break`, structured `switch`. When a graph is irreducible it emits a **correct state machine**, never a comment-only stub |
| JVM semantics | 32-bit `intdiv`/`intrem`, shifts, narrowing casts, `f2i` saturation, 0-based **bounds-checked** arrays, Java booleans, `StringBuilder`, `Math`, boxed types, `String` methods, `try/catch` via `pcall`, `invokedynamic` lambdas and method references |
| Runtime | `jvm.lua` is Lua 5.1 / LuaJIT safe (no `goto`, no bitwise operators, no `//`), because that is what Luanti ships |

Example. This Java:

```java
public int sumTo(int n) {
    int s = 0;
    for (int i = 1; i <= n; i++) { s += i; }
    return s;
}
```

becomes this Lua (real output):

```lua
function Demo:sumTo(v1)
  local v2, v3
  v2 = 0
  v3 = 1
  while true do
    if v3 > v1 then break end
    v2 = v2 + v3
    v3 = v3 + 1
  end
  return v2
end
```

Methods the structurer cannot prove are emitted as a dispatch loop over basic
blocks, with the operand stack in a table. That output is longer, but it
executes every instruction, so its result can be compared against the JVM.

### Lua → Java

Input: `.lua` files, Lua 5.1 – 5.4 syntax — long strings and comments, every
escape, hex floats, `goto`/labels, `<const>`/`<close>`, varargs, multiple
assignment and returns, numeric and generic `for`, metatables and every
operator. Output: one Java class per file plus a small self-contained runtime,
Java 8, no dependencies.

| Lua | Java |
| --- | --- |
| `nil`, booleans, numbers, strings | `null`, `Boolean`, `Double`, `String` (all `Object`) |
| table | `LuaTable` — array part plus hash part, border semantics, insertion-order iteration |
| function, closure, upvalue | `LuaFunction` plus a `Cell[]` of captured boxes |
| multiple returns, varargs | `Object[]` |
| `a and b`, `a or b` | `LuaRuntime.and(a, Supplier)` — short circuit preserved |
| `#t`, `t .. s`, `==`, `<` | metamethod-aware runtime helpers |
| metatables | `__index`, `__newindex`, `__call`, `__add` … `__unm`, `__concat`, `__len`, `__eq`, `__lt`, `__le`, `__tostring`, `__metatable`, `__pairs` |
| `goto` | `continue` for the loop idiom, a labelled `switch (pc)` state machine otherwise |
| standard library | `string` (with a Lua pattern engine), `table`, `math`, `os`, `io.write`, `pcall`, `xpcall`, `select`, `pairs`, `ipairs`, `next`, `rawget` … |
| coroutine | `LuaCoroutine` — `create`, `resume`, `yield`, `wrap`, `status`, `running`, `isyieldable`, `close`, each coroutine on its own daemon thread |
| `utf8` | `char`, `len`, `codepoint`, `offset`, `codes`, `charpattern` (code points, because strings are Java strings) |

Every Lua local becomes a `Cell`, so a closure and its parent share the same
variable, exactly like a Lua upvalue. That is also what makes the `and`/`or`
`Supplier` lambdas legal Java.

Coroutines are stackful: `yield` can happen inside a helper, a metamethod or a
`pcall`, so no source rewriting can suspend the call. The runtime therefore
runs each coroutine on its own daemon thread and passes values over two
one-slot queues; `resume` returns `true, ...` or `false, error`, `wrap`
re-raises, `status` reports `suspended`/`running`/`normal`/`dead`, and
`close` unwinds the thread.

Example. This Lua:

```lua
local function fact(n)
  if n <= 1 then return 1 end
  return n * fact(n - 1)
end
```

becomes (abridged):

```java
private static Object[] fn1(final Cell[] up, final Object[] args) {
    final Cell n = Cell.of(args.length > 0 ? args[0] : null);
    if (LuaRuntime.truthy(LuaRuntime.le(n.v, Double.valueOf(1.0)))) {
        return LuaRuntime.ret(Double.valueOf(1.0));
    }
    return LuaRuntime.ret(LuaRuntime.mul(n.v, LuaRuntime.one(
        LuaRuntime.call(up[0].v, LuaRuntime.args(LuaRuntime.sub(n.v, Double.valueOf(1.0)))))));
}
```

Run `translate.py lua2java --compile --run` to get a working Java program and
compare its output against the original script.

### Fidelity and limits

Both translators are static. They do the whole language, but they cannot
invent things that do not exist on the other side:

**Java → Lua**

- The output is Lua that reproduces the bytecode, not a restoration of the
  original Java source. Comments are not recovered (they are not in the class
  file).
- Game and engine APIs are not present. Calling a class that was not translated
  resolves through `jvm.static` / `jvm.invoke_method` and returns `nil`;
  constructing one returns an empty object. Either way the missing name is
  recorded in `jvm.missing`, so you can see exactly which Lua adapters to write.
- `int` arithmetic wraps at 32 bits, like the JVM: `iadd`/`isub`/`imul` use
  around-32-bit helpers, and `imul` multiplies in 16-bit halves so even
  `123456789 * 987654321` gives the exact Java result. `long` values above
  2^53 lose precision on Lua 5.1 / LuaJIT, where every number is a double.
- A Java `char` is carried as a one-character Lua string (Lua has no character
  type) and converted to its code unit for arithmetic, int comparisons and
  `switch`, so `31 * h + s.charAt(i)` hashes match the JVM.
- Overloads with the same argument count dispatch to the first match.
- Exception *types* are approximated (pcall plus handler dispatch), so
  `catch (SpecificException)` may catch a broader error.
- Reflection, threads, `synchronized` and native methods have no Lua
  equivalent. They are reported, not faked.

**Lua → Java**

- Numbers are doubles (Lua 5.1 semantics, no integer sub-type).
- Strings are Java `String`s, so byte-oriented functions count UTF-16 units
  rather than UTF-8 bytes for non-ASCII text.
- Every label/goto shape that Lua accepts is lowered to a Java state machine,
  including labels inside a `repeat` body. A `goto` to a label that does not
  exist is reported (Lua rejects it too).
- `local x <close>` is reported; finalisation is not translated.
- `require`, `io.open` and `debug` are not implemented in the runtime; calls
  raise a Lua error at run time. `io.write`, `os.time`, `os.clock`, `os.date`,
  `os.difftime`, `os.getenv`, `os.remove`, `os.rename`, `os.tmpname`,
  `coroutine.*` and the whole `utf8` library are implemented.
- `coroutine.yield` works across `pcall` and Java helpers (it is thread based),
  which is more permissive than Lua, where a C boundary blocks a yield.
- `utf8` counts code points, not UTF-8 bytes, because strings are Java strings.
- Runtime error messages have no `file:line:` prefix or stack trace.

### Verifying a translation

- `--check` (Java → Lua) runs the built-in dependency-free Lua checker over
  every generated file.
- `--compile` and `--run` (Lua → Java) call `javac` and `java` for you.
- The test-suite translates real compiled classes, runs the generated Lua with
  `lupa`, and compiles and executes the generated Java, comparing output with
  the same program under a real Lua interpreter when one is available.

## How it works

```
port.py                  mod CLI: input expansion, game detection, orchestration
translate.py             Java <-> Lua CLI (java2lua / lua2java)
mcporter/
  jarfs.py               virtual filesystem over .jar/.zip/dir/source trees
  detect.py              identify the mod & loader across all metadata formats
  assets.py              asset/lang/model/texture index (+ vanilla fallback)
  vanilla_map.py         Minecraft -> Luanti name/id mapping
  registry.py            discover blocks/items/tools/food (assets + bytecode)
  recipes.py             recipe + tag translation
  loot.py                loot-table -> node drop translation
  classfile.py           JVM .class parser (constant pool, Code attribute)
  j2l.py                 JVM bytecode -> Lua (CFG, structuring, shared jvm.lua)
  lua_ast.py             the Lua AST shared by the parser and the emitter
  luaparse.py            full Lua 5.1-5.4 lexer and parser
  l2j.py                 Lua AST -> Java 8 sources
  java_runtime.py        the generated LuaRuntime/LuaTable/Cell/... Java runtime
  emit.py                write the Luanti mod (init/blocks/items/recipes/...)
  report.py              TRANSLATION_REPORT.md + .mcporter_report.json
  luacheck.py            dependency-free Lua syntax sanity check
  png.py                 PNG decode/encode/composite (stdlib only)
  games.py               detect installed Luanti games & pick a profile
  util.py                small helpers (json, lua quoting, sanitising)
```

## Development

```bash
# run the test-suite (builds tiny synthetic mods and real class files on the
# fly; no network, no downloaded mods, no assets)
python3 -m unittest discover -s tests -v

# optional extras that unlock more tests:
#   pip install lupa      # runs the generated Lua and compares behaviour
#   a JDK on PATH         # compiles and runs the generated Java

# byte-compile everything
python3 -m py_compile port.py translate.py mcporter/*.py
```

The tests create minimal Fabric/datapack archives, real JVM class files,
Lua source and Java sources on the fly, then check that the full pipeline
produces structurally valid output. `tests/test_translate_cli.py` also ships
one 676-byte compiled class as base64, so `java2lua` is covered on machines
without a JDK.

## Contributing

Issues and pull requests are welcome. If a specific mod converts badly, open an
issue with the mod name, its Minecraft version, the loader, and the generated
`TRANSLATION_REPORT.md`. That report is designed to make problems reproducible.

## License

The `mcporter` *software itself* is released under the [MIT License](LICENSE).
That license covers **only this tool's source code**. It does **not** grant you
any rights to the Minecraft mods you run through it, nor to anything the tool
produces from them.

## Legal, licensing & liability

**This section is a plain-language summary, not legal advice. If you plan to
distribute anything, consult a qualified lawyer in your jurisdiction.**

### 1. Converted mods are derivative works, so you need permission to share them

A mod produced by `mcporter` is a derivative work of the original Minecraft mod.
It typically embeds or reproduces the original author's textures, models,
sounds, music, language files, code, names and other creative work.

- **Do not distribute, publish, upload, mirror, sell or otherwise share a
  converted mod unless the original author has explicitly allowed it.**
- **Read and obey the original mod's license** (for example All Rights
  Reserved, CC-BY-NC, GPL, MIT, and so on) and **the author's stated rules**,
  including any rules about ports/conversions, credit, commercial use,
  modification, or redistribution.
- Some licenses **forbid derivative works or redistribution entirely**; many
  authors require you to **ask for permission first**. If the license is
  unclear or says "All Rights Reserved", assume you may **not** share your
  conversion.
- Give proper **credit** to the original author wherever they require it.
- Remember that Minecraft's own assets and terms are owned by Mojang/Microsoft
  and are subject to their rules as well.

**The safe default: keep your conversion private.** Use it for yourself. If you
want to share it, contact the original author, explain what you did, and get
their permission in writing before you post it anywhere.

### 2. No warranty

`mcporter` and everything it produces are provided **"as is", without warranty
of any kind**, express or implied, including but not limited to the warranties
of merchantability, fitness for a particular purpose, title and
non-infringement. The tool is experimental, best-effort and may be wrong,
incomplete, or produce broken output.

### 3. Limitation of liability

To the maximum extent permitted by applicable law, **XPDevs (the author of
`mcporter`) and any contributors accept no liability and no responsibility
whatsoever** for:

- any use or misuse of this tool;
- any copyright, trademark, license or other intellectual-property
  infringement you commit (or that arises) by running this tool or by
  distributing anything it produces;
- any legal claims, takedown requests, DMCA notices, bans, account
  terminations, damages, losses, costs or expenses of any kind; and
- any direct, indirect, incidental, special, consequential or punitive damages
  arising out of or in connection with the tool or its output.

**You, the user, are solely and entirely responsible** for how you use
`mcporter`, for the mods you convert, and for anything you choose to do with
the results, including obtaining any and all permissions and complying with
all applicable licenses and laws. By using this tool you accept these terms.

### 4. Not affiliated

`mcporter` is an independent project maintained by **XPDevs**
(https://github.com/XPDevs). It is **not affiliated with, endorsed by, or
sponsored by** Mojang, Microsoft, the Luanti project, or any Minecraft mod
author. "Minecraft" is a trademark of Mojang Synergies AB. "Luanti" and
"Minetest" belong to their respective owners. All mod names, trademarks and
copyrights belong to their respective owners.
