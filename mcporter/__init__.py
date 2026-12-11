"""
mcporter - a from-scratch, pure-Python Minecraft -> Luanti mod translation
toolkit, plus a bidirectional Java <-> Lua translator.

No third-party dependencies. Everything (zip access, PNG decoding/encoding,
Java .class parsing, Lua parsing, JSON recipe/model parsing, Lua and Java
generation) is implemented here on top of the Python standard library.

The first design goal is *best-effort static translation* of arbitrary
Minecraft mods into playable Luanti/VoxeLibre/MineClone mods:

    assets   (lang / textures / models / sounds)  -> copied + remapped
    registry (blocks / items / tools / food)       -> register_node / register_craftitem
    recipes  (crafting / cooking / stonecutting)   -> register_craft
    loot     (block drops)                         -> node drop tables
    text     (all shipped locales)                 -> Luanti locale/*.tr
    classes  (compiled Java)                       -> logic/*.lua + jvm.lua

The second is a general translator, independent of Minecraft:

    j2l  JVM bytecode      -> Lua (CFG, structuring, state-machine fallback)
    l2j  Lua source        -> Java 8 (Cell-boxed locals, LuaRuntime)

Anything that requires runtime Java (custom entities, GUIs, networking,
client rendering, mixins, redstone logic, ...) cannot be translated by static
analysis and is instead *reported* with a confidence rating so a human can
finish the port. See mcporter/emit.py and mcporter/report.py.
"""

__version__ = "0.2.0"
