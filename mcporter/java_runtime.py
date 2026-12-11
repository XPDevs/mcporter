"""
Java source of the runtime that makes Lua -> Java output *behave* like Lua.

The emitter (`mcporter/l2j.py`) writes these files next to the translated
class, so the result is a self-contained Java program that needs nothing but
a JDK:

    LuaRuntime.java   value model, coercion, arithmetic, metamethods,
                      the standard library (string/math/table/os/io) and a
                      Lua 5.x pattern matcher
    LuaTable.java     array + hash table with Lua length/next semantics
    LuaFunction.java  interface for translated and native functions
    Cell.java         one mutable box per Lua local (closures capture it)
    LuaError.java     `error()` payload that `pcall` catches

Values are plain Java objects: null = nil, Boolean, Double (every Lua
number), String, LuaTable, LuaFunction.  That keeps a translated program
readable and lets it call any Java method that takes Object.

`__PACKAGE_DECL__` is replaced with `package <name>;` when a package is
requested.  Java 8 source level.
"""

from __future__ import annotations

_CELL = r'''__PACKAGE_DECL__/**
 * One mutable cell per Lua local variable.
 *
 * Lua variables are shared between a function and every closure created
 * inside it. Java locals cannot be mutated through a lambda or an anonymous
 * class unless they are effectively final, so the translator boxes every
 * local in a Cell and passes the Cell itself into closures. Writes go
 * through {@link #v}, reads read {@link #v}.
 */
public final class Cell {
    public Object v;

    public Cell(Object v) {
        this.v = v;
    }

    public static Cell of(Object v) {
        return new Cell(v);
    }

    @Override
    public String toString() {
        return String.valueOf(v);
    }
}
'''

_LUA_FUNCTION = r'''__PACKAGE_DECL__/**
 * A callable Lua value.
 *
 * Translated function bodies are static methods with the signature
 * {@code Object[] fn(Cell[] up, Object[] args)}; a closure is an anonymous
 * implementation of this interface that holds the upvalue cells and forwards
 * the call. `LuaRuntime.call` also accepts Java objects for convenience.
 */
public interface LuaFunction {
    /** Invoke with the given argument list; returns all result values. */
    Object[] invoke(Object[] args);
}
'''

_LUA_ERROR = r'''__PACKAGE_DECL__/**
 * A Lua error raised by {@code error()}, {@code assert()} or a runtime fault.
 *
 * The payload is kept as a Lua value (not just a message) because Lua programs
 * routinely throw tables and numbers. {@code pcall} returns it unchanged.
 */
public final class LuaError extends RuntimeException {
    private static final long serialVersionUID = 1L;

    /** The Lua value that was passed to {@code error()} (or a message). */
    public final Object value;

    public LuaError(Object value) {
        super(LuaRuntime.toDisplay(value));
        this.value = value;
    }
}
'''

_LUA_TABLE = r'''__PACKAGE_DECL__import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * A Lua table: a dense 1..n array part plus an insertion-ordered hash part.
 *
 * Integer keys go to the array part whenever they extend it or fall inside
 * it, exactly like a Lua table, so {@code t[1]}, {@code #t} and
 * {@code ipairs(t)} behave as expected. Every other key (including
 * non-integral numbers, negative numbers, strings, booleans, tables and
 * functions) goes to the hash part. A null value is a hole: it is removed
 * from the hash part and kept as a null in the array part so later indices
 * do not shift.
 *
 * Iteration order is deterministic: array part ascending, then hash part in
 * insertion order. Lua does not promise an order, but a stable one makes
 * generated code testable.
 */
public final class LuaTable {
    private final ArrayList<Object> array = new ArrayList<Object>();
    private final LinkedHashMap<Object, Object> hash = new LinkedHashMap<Object, Object>();

    /** Optional metatable (set by setmetatable and used by LuaRuntime). */
    public LuaTable metatable;

    public static boolean isIntegerKey(Object key) {
        if (!(key instanceof Double)) {
            return false;
        }
        double d = ((Double) key).doubleValue();
        return d == Math.rint(d) && !Double.isInfinite(d) && !Double.isNaN(d);
    }

    /** Raw read, bypassing metamethods. */
    public Object get(Object key) {
        if (key == null) {
            return null;
        }
        if (isIntegerKey(key)) {
            double d = ((Double) key).doubleValue();
            if (d >= 1 && d <= array.size()) {
                return array.get((int) d - 1);
            }
        }
        return hash.get(key);
    }

    /** Raw write, bypassing metamethods. */
    public void put(Object key, Object value) {
        if (key == null) {
            throw new LuaError("table index is nil");
        }
        if (key instanceof Double && Double.isNaN(((Double) key).doubleValue())) {
            throw new LuaError("table index is NaN");
        }
        if (isIntegerKey(key)) {
            double d = ((Double) key).doubleValue();
            if (d >= 1 && d <= Integer.MAX_VALUE) {
                int idx = (int) d;
                if (idx <= array.size()) {
                    array.set(idx - 1, value);
                    return;
                }
                if (idx == array.size() + 1) {
                    hash.remove(Double.valueOf(d));
                    array.add(value);
                    return;
                }
            }
        }
        if (value == null) {
            hash.remove(key);
        } else {
            hash.put(key, value);
        }
    }

    /** Number of entries in the array part, ignoring trailing holes. */
    public int size() {
        return array.size();
    }

    /**
     * A Lua border of the table (the value reported by the {@code #} operator).
     *
     * Every border is legal Lua, but a translated program must agree with a
     * real interpreter, so this returns the *first* border: 0 when the table
     * starts with a hole, otherwise the index before the first hole. A dense
     * table continues into the hash part for integer keys past the array.
     */
    public int length() {
        int n = array.size();
        for (int i = 0; i < n; i++) {
            if (array.get(i) == null) {
                return i;
            }
        }
        int len = n;
        while (hash.containsKey(Double.valueOf(len + 1))) {
            len++;
        }
        return len;
    }

    /** True when the key exists with a non-nil value. */
    public boolean has(Object key) {
        return get(key) != null;
    }

    /**
     * Sequence used by `next` and `pairs`: array part (ascending, skipping
     * holes) then hash part (insertion order). Returns a two element array
     * {key, value} or null at the end.
     *
     * @param key the previous key, or null to start
     */
    public Object[] nextPair(Object key) {
        int start = 0;
        int size = array.size();
        boolean fromHash = false;
        if (key != null) {
            if (isIntegerKey(key)) {
                double d = ((Double) key).doubleValue();
                if (d >= 1 && d <= size) {
                    start = (int) d; // continue after this index
                } else {
                    fromHash = true;
                }
            } else {
                fromHash = true;
            }
            if (fromHash && !hash.containsKey(key)) {
                throw new LuaError("invalid key to 'next'");
            }
        }
        if (!fromHash) {
            for (int i = start; i < size; i++) {
                if (array.get(i) != null) {
                    return new Object[] {Double.valueOf(i + 1), array.get(i)};
                }
            }
        }
        boolean seen = key == null || !fromHash;
        for (Map.Entry<Object, Object> e : hash.entrySet()) {
            if (!seen) {
                if (e.getKey().equals(key)) {
                    seen = true;
                }
                continue;
            }
            return new Object[] {e.getKey(), e.getValue()};
        }
        return null;
    }

    /** All keys in iteration order (used by table.sort/sort helpers). */
    public java.util.List<Object> keys() {
        ArrayList<Object> out = new ArrayList<Object>();
        for (int i = 0; i < array.size(); i++) {
            if (array.get(i) != null) {
                out.add(Double.valueOf(i + 1));
            }
        }
        out.addAll(hash.keySet());
        return out;
    }

    @Override
    public String toString() {
        return "table: 0x" + Integer.toHexString(System.identityHashCode(this));
    }
}
'''

_LUA_RUNTIME = r'''__PACKAGE_DECL__import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Random;

/**
 * Lua semantics on the JVM.
 *
 * Every helper here exists so translated Lua stays readable: generated code
 * calls {@code LuaRuntime.add(a, b)} instead of inlining coercion rules, and
 * the standard library lives in the same class so no extra dependencies are
 * needed. The value model is described in {@link LuaTable}.
 *
 * Two deliberate deviations from a native Lua build: every number is a
 * double (so {@code 2^10} prints {@code 1024}, not {@code 1024.0}), and a
 * string is a Java String (Unicode text), so {@code #} and the byte oriented
 * string functions count UTF-16 units rather than UTF-8 bytes when the text
 * is not ASCII.
 */
public final class LuaRuntime {
    private LuaRuntime() {
    }

    /** Marker key: the matching table-constructor value is expanded. */
    public static final Object EXPAND = new Object() {
        @Override
        public String toString() {
            return "<expand>";
        }
    };

    /** Global environment shared by every translated chunk. */
    public static final LuaTable GLOBALS = new LuaTable();

    private static final Random RNG = new Random();
    private static final String[] TYPE_NAMES = {
        "nil", "boolean", "number", "string", "table", "function", "userdata"
    };

    // =====================================================================
    // Values and coercion
    // =====================================================================

    /** Lua truthiness: only nil and false are false. */
    public static boolean truthy(Object v) {
        return v != null && v != Boolean.FALSE;
    }

    /** The first value of a multiple-result list, or null. */
    public static Object one(Object[] values) {
        return values == null || values.length == 0 ? null : values[0];
    }

    /** Wrap a single value as a result list. */
    public static Object[] values(Object v) {
        return new Object[] {v};
    }

    /** The Lua type name of a value. */
    public static String type(Object v) {
        if (v == null) {
            return "nil";
        }
        if (v instanceof Boolean) {
            return "boolean";
        }
        if (v instanceof Double) {
            return "number";
        }
        if (v instanceof String) {
            return "string";
        }
        if (v instanceof LuaTable) {
            return "table";
        }
        if (v instanceof LuaFunction) {
            return "function";
        }
        if (v instanceof LuaCoroutine) {
            return "thread";
        }
        return "userdata";
    }

    /** Number coercion; returns null when the value is not a number. */
    public static Double toNumber(Object v) {
        if (v instanceof Double) {
            return (Double) v;
        }
        if (v instanceof String) {
            String s = ((String) v).trim();
            if (s.isEmpty() || !isNumericLiteral(s)) {
                return null;
            }
            try {
                boolean neg = s.charAt(0) == '-';
                String body = (s.charAt(0) == '-' || s.charAt(0) == '+') ? s.substring(1) : s;
                if (body.length() > 2 && (body.startsWith("0x") || body.startsWith("0X"))) {
                    long n = Long.parseLong(body.substring(2), 16);
                    return Double.valueOf(neg ? -n : n);
                }
                return Double.valueOf(Double.parseDouble(s));
            } catch (NumberFormatException e) {
                return null;
            }
        }
        return null;
    }

    private static boolean isNumericLiteral(String s) {
        int i = 0;
        int n = s.length();
        if (i < n && (s.charAt(i) == '+' || s.charAt(i) == '-')) {
            i++;
        }
        if (i + 1 < n && s.charAt(i) == '0' && (s.charAt(i + 1) == 'x' || s.charAt(i + 1) == 'X')) {
            i += 2;
            int digits = 0;
            while (i < n && Character.digit(s.charAt(i), 16) >= 0) {
                i++;
                digits++;
            }
            return digits > 0 && i == n;
        }
        boolean digits = false;
        while (i < n && Character.isDigit(s.charAt(i))) {
            i++;
            digits = true;
        }
        if (i < n && s.charAt(i) == '.') {
            i++;
            while (i < n && Character.isDigit(s.charAt(i))) {
                i++;
                digits = true;
            }
        }
        if (!digits) {
            return false;
        }
        if (i < n && (s.charAt(i) == 'e' || s.charAt(i) == 'E')) {
            i++;
            if (i < n && (s.charAt(i) == '+' || s.charAt(i) == '-')) {
                i++;
            }
            int exp = 0;
            while (i < n && Character.isDigit(s.charAt(i))) {
                i++;
                exp++;
            }
            if (exp == 0) {
                return false;
            }
        }
        return i == n;
    }

    private static double asNumber(Object v, String what) {
        Double d = toNumber(v);
        if (d == null) {
            throw new LuaError("attempt to perform arithmetic on a " + type(v)
                    + " value (" + what + ")");
        }
        return d.doubleValue();
    }

    private static long asInteger(Object v, String what) {
        double d = asNumber(v, what);
        if (Double.isNaN(d) || Double.isInfinite(d)) {
            throw new LuaError("number has no integer representation (" + what + ")");
        }
        return (long) d;
    }

    /** Lua number formatting: integral values print without a decimal point. */
    public static String numberToString(double d) {
        if (Double.isNaN(d)) {
            return "nan";
        }
        if (Double.isInfinite(d)) {
            return d > 0 ? "inf" : "-inf";
        }
        if (d == Math.rint(d) && Math.abs(d) < 1e15) {
            return new java.math.BigDecimal(d).setScale(0).toPlainString();
        }
        String s = String.format(Locale.ROOT, "%.14g", d);
        int e = s.indexOf('e');
        String mantissa = e >= 0 ? s.substring(0, e) : s;
        String exponent = e >= 0 ? s.substring(e) : "";
        if (mantissa.indexOf('.') >= 0) {
            int end = mantissa.length();
            while (end > 0 && mantissa.charAt(end - 1) == '0') {
                end--;
            }
            if (end > 0 && mantissa.charAt(end - 1) == '.') {
                end--;
            }
            mantissa = mantissa.substring(0, end);
        }
        return mantissa + exponent;
    }

    /** {@code tostring}: never throws, honours __tostring. */
    public static String toLuaString(Object v) {
        if (v == null) {
            return "nil";
        }
        if (v instanceof Boolean) {
            return ((Boolean) v).booleanValue() ? "true" : "false";
        }
        if (v instanceof Double) {
            return numberToString(((Double) v).doubleValue());
        }
        if (v instanceof String) {
            return (String) v;
        }
        Object h = metamethod(v, "__tostring");
        if (h != null) {
            return toLuaString(one(call(h, new Object[] {v})));
        }
        return String.valueOf(v);
    }

    /** A safe rendering used in error messages, even for tables. */
    public static String toDisplay(Object v) {
        try {
            return toLuaString(v);
        } catch (RuntimeException e) {
            return type(v);
        }
    }

    /** {@code tonumber(v [, base])}. */
    public static Object tonumber(Object v, Object base) {
        if (base == null) {
            Double d = toNumber(v);
            return d;
        }
        if (!(v instanceof String)) {
            Double d = toNumber(v);
            return d;
        }
        int b = (int) asInteger(base, "tonumber");
        if (b < 2 || b > 36) {
            throw new LuaError("bad argument #2 to 'tonumber' (base out of range)");
        }
        String s = ((String) v).trim().toLowerCase(Locale.ROOT);
        boolean neg = false;
        int i = 0;
        if (i < s.length() && (s.charAt(i) == '-' || s.charAt(i) == '+')) {
            neg = s.charAt(i) == '-';
            i++;
        }
        long n = 0;
        int digits = 0;
        for (; i < s.length(); i++) {
            int digit = Character.digit(s.charAt(i), b);
            if (digit < 0) {
                return null;
            }
            n = n * b + digit;
            digits++;
        }
        if (digits == 0) {
            return null;
        }
        return Double.valueOf(neg ? -n : n);
    }

    // =====================================================================
    // Result / argument list helpers
    // =====================================================================

    /** Build a Lua result list; a final Object[] is expanded. */
    public static Object[] args(Object... parts) {
        ArrayList<Object> out = new ArrayList<Object>(parts.length + 1);
        for (int i = 0; i < parts.length; i++) {
            Object p = parts[i];
            if (i == parts.length - 1 && p instanceof Object[]) {
                Object[] tail = (Object[]) p;
                for (int j = 0; j < tail.length; j++) {
                    out.add(tail[j]);
                }
            } else {
                out.add(p);
            }
        }
        return out.toArray();
    }

    /** Alias of {@link #args} used for `return` statements. */
    public static Object[] ret(Object... parts) {
        return args(parts);
    }

    /** A slice of the argument list, as used by `...`. */
    public static Object[] varargs(Object[] args, int from) {
        if (from >= args.length) {
            return new Object[0];
        }
        return Arrays.copyOfRange(args, from, args.length);
    }

    // =====================================================================
    // Arithmetic
    // =====================================================================

    private static Object metaBin(Object a, Object b, String event) {
        Object h = metamethod(a, event);
        if (h == null) {
            h = metamethod(b, event);
        }
        return h;
    }

    public static Object add(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            return Double.valueOf(x.doubleValue() + y.doubleValue());
        }
        return callMeta(a, b, "__add", "+");
    }

    public static Object sub(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            return Double.valueOf(x.doubleValue() - y.doubleValue());
        }
        return callMeta(a, b, "__sub", "-");
    }

    public static Object mul(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            return Double.valueOf(x.doubleValue() * y.doubleValue());
        }
        return callMeta(a, b, "__mul", "*");
    }

    public static Object div(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            return Double.valueOf(x.doubleValue() / y.doubleValue());
        }
        return callMeta(a, b, "__div", "/");
    }

    public static Object idiv(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            return Double.valueOf(Math.floor(x.doubleValue() / y.doubleValue()));
        }
        return callMeta(a, b, "__idiv", "//");
    }

    public static Object mod(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            double q = x.doubleValue() - Math.floor(x.doubleValue() / y.doubleValue()) * y.doubleValue();
            return Double.valueOf(q);
        }
        return callMeta(a, b, "__mod", "%");
    }

    public static Object pow(Object a, Object b) {
        Double x = toNumber(a);
        Double y = toNumber(b);
        if (x != null && y != null) {
            return Double.valueOf(Math.pow(x.doubleValue(), y.doubleValue()));
        }
        return callMeta(a, b, "__pow", "^");
    }

    private static Object callMeta(Object a, Object b, String event, String op) {
        Object h = metaBin(a, b, event);
        if (h != null) {
            return one(call(h, new Object[] {a, b}));
        }
        Object bad = toNumber(a) == null ? a : b;
        throw new LuaError("attempt to perform arithmetic on a " + type(bad)
                + " value (" + op + ")");
    }

    public static Object unm(Object a) {
        Double x = toNumber(a);
        if (x != null) {
            return Double.valueOf(-x.doubleValue());
        }
        Object h = metamethod(a, "__unm");
        if (h != null) {
            return one(call(h, new Object[] {a, a}));
        }
        throw new LuaError("attempt to perform arithmetic on a " + type(a) + " value");
    }

    public static Object bnot(Object a) {
        return Double.valueOf(~asInteger(a, "~"));
    }

    public static Object band(Object a, Object b) {
        return Double.valueOf(asInteger(a, "&") & asInteger(b, "&"));
    }

    public static Object bor(Object a, Object b) {
        return Double.valueOf(asInteger(a, "|") | asInteger(b, "|"));
    }

    public static Object bxor(Object a, Object b) {
        return Double.valueOf(asInteger(a, "~") ^ asInteger(b, "~"));
    }

    public static Object shl(Object a, Object b) {
        return Double.valueOf(asInteger(a, "<<") << asInteger(b, "<<"));
    }

    public static Object shr(Object a, Object b) {
        return Double.valueOf(asInteger(a, ">>") >> asInteger(b, ">>"));
    }

    // =====================================================================
    // Comparison, length, concatenation
    // =====================================================================

    public static boolean eq(Object a, Object b) {
        if (a == b) {
            return true;
        }
        if (a == null || b == null) {
            return false;
        }
        if (a instanceof Double && b instanceof Double) {
            return ((Double) a).doubleValue() == ((Double) b).doubleValue();
        }
        if (a instanceof String && b instanceof String) {
            return a.equals(b);
        }
        if (a instanceof Boolean && b instanceof Boolean) {
            return a.equals(b);
        }
        if (a instanceof LuaTable && b instanceof LuaTable) {
            Object h = metamethod(a, "__eq");
            if (h == null) {
                h = metamethod(b, "__eq");
            }
            if (h != null) {
                return truthy(one(call(h, new Object[] {a, b})));
            }
        }
        return false;
    }

    public static boolean ne(Object a, Object b) {
        return !eq(a, b);
    }

    public static boolean lt(Object a, Object b) {
        if (a instanceof Double && b instanceof Double) {
            return ((Double) a).doubleValue() < ((Double) b).doubleValue();
        }
        if (a instanceof String && b instanceof String) {
            return ((String) a).compareTo((String) b) < 0;
        }
        Object h = metaBin(a, b, "__lt");
        if (h != null) {
            return truthy(one(call(h, new Object[] {a, b})));
        }
        throw new LuaError("attempt to compare " + type(a) + " with " + type(b));
    }

    public static boolean le(Object a, Object b) {
        if (a instanceof Double && b instanceof Double) {
            return ((Double) a).doubleValue() <= ((Double) b).doubleValue();
        }
        if (a instanceof String && b instanceof String) {
            return ((String) a).compareTo((String) b) <= 0;
        }
        Object h = metaBin(a, b, "__le");
        if (h != null) {
            return truthy(one(call(h, new Object[] {a, b})));
        }
        Object rh = metaBin(b, a, "__lt");
        if (rh != null) {
            return !truthy(one(call(rh, new Object[] {b, a})));
        }
        throw new LuaError("attempt to compare " + type(a) + " with " + type(b));
    }

    public static boolean gt(Object a, Object b) {
        return lt(b, a);
    }

    public static boolean ge(Object a, Object b) {
        return le(b, a);
    }

    /** The `#` operator. */
    public static Object len(Object v) {
        if (v instanceof String) {
            return Double.valueOf(((String) v).length());
        }
        Object h = metamethod(v, "__len");
        if (h != null) {
            return one(call(h, new Object[] {v}));
        }
        if (v instanceof LuaTable) {
            return Double.valueOf(((LuaTable) v).length());
        }
        throw new LuaError("attempt to get length of a " + type(v) + " value");
    }

    /** The `..` operator. */
    public static Object concat(Object a, Object b) {
        if ((a instanceof String || a instanceof Double)
                && (b instanceof String || b instanceof Double)) {
            return toLuaString(a) + toLuaString(b);
        }
        Object h = metaBin(a, b, "__concat");
        if (h != null) {
            return one(call(h, new Object[] {a, b}));
        }
        Object bad = (a instanceof String || a instanceof Double) ? b : a;
        throw new LuaError("attempt to concatenate a " + type(bad) + " value");
    }

    public static boolean not_(Object v) {
        return !truthy(v);
    }

    /** `a and b`, with `b` already evaluated by the caller's supplier. */
    public static Object and(Object a, java.util.function.Supplier<Object> b) {
        return truthy(a) ? b.get() : a;
    }

    /** `a or b`, with `b` already evaluated by the caller's supplier. */
    public static Object or(Object a, java.util.function.Supplier<Object> b) {
        return truthy(a) ? a : b.get();
    }

    // =====================================================================
    // Tables, metatables, indexing
    // =====================================================================

    /** Raw metatable of a value, without the __metatable guard. */
    public static LuaTable rawMetatable(Object v) {
        if (v instanceof LuaTable) {
            return ((LuaTable) v).metatable;
        }
        return null;
    }

    /** Value of a metamethod, or null. */
    public static Object metamethod(Object v, String event) {
        LuaTable mt = rawMetatable(v);
        return mt == null ? null : mt.get(event);
    }

    /** `getmetatable`, honouring __metatable. */
    public static Object getmetatable(Object v) {
        LuaTable mt = rawMetatable(v);
        if (mt == null) {
            return null;
        }
        Object guard = mt.get("__metatable");
        return guard != null ? guard : mt;
    }

    /** `setmetatable`; returns the table. */
    public static Object setmetatable(Object v, Object mt) {
        if (!(v instanceof LuaTable)) {
            throw new LuaError("bad argument #1 to 'setmetatable' (table expected, got "
                    + type(v) + ")");
        }
        if (mt != null && !(mt instanceof LuaTable)) {
            throw new LuaError("bad argument #2 to 'setmetatable' (nil or table expected, got "
                    + type(mt) + ")");
        }
        LuaTable t = (LuaTable) v;
        if (t.metatable != null && t.metatable.get("__metatable") != null) {
            throw new LuaError("cannot change a protected metatable");
        }
        t.metatable = (LuaTable) mt;
        return t;
    }

    /** Raw `t[k]`, also providing the string library for `("x"):upper()`. */
    public static Object rawIndex(Object t, Object key) {
        if (t instanceof LuaTable) {
            return ((LuaTable) t).get(key);
        }
        if (t instanceof String && key instanceof String) {
            return STRING_LIB.get(key);
        }
        return null;
    }

    /** `t[k]` with the __index chain. */
    public static Object index(Object t, Object key) {
        Object cur = t;
        for (int guard = 0; guard < 200; guard++) {
            if (cur == null) {
                throw new LuaError("attempt to index a nil value");
            }
            if (!(cur instanceof LuaTable) && !(cur instanceof String)) {
                throw new LuaError("attempt to index a " + type(cur) + " value");
            }
            Object v = rawIndex(cur, key);
            if (v != null) {
                return v;
            }
            Object h = metamethod(cur, "__index");
            if (h == null) {
                return null;
            }
            if (h instanceof LuaFunction) {
                return one(call(h, new Object[] {cur, key}));
            }
            cur = h;
        }
        throw new LuaError("'__index' chain too long; possible loop");
    }

    /** `t[k] = v` with __newindex. */
    public static void setIndex(Object t, Object key, Object value) {
        if (t instanceof LuaTable) {
            LuaTable table = (LuaTable) t;
            Object h = metamethod(table, "__newindex");
            if (h == null || table.get(key) != null) {
                table.put(key, value);
                return;
            }
            if (h instanceof LuaFunction) {
                call(h, new Object[] {t, key, value});
                return;
            }
            setIndex(h, key, value);
            return;
        }
        throw new LuaError("attempt to index a " + type(t) + " value");
    }

    public static Object rawget(Object t, Object key) {
        if (!(t instanceof LuaTable)) {
            throw new LuaError("bad argument #1 to 'rawget' (table expected, got " + type(t) + ")");
        }
        return ((LuaTable) t).get(key);
    }

    public static Object rawset(Object t, Object key, Object value) {
        if (!(t instanceof LuaTable)) {
            throw new LuaError("bad argument #1 to 'rawset' (table expected, got " + type(t) + ")");
        }
        ((LuaTable) t).put(key, value);
        return t;
    }

    public static boolean rawequal(Object a, Object b) {
        if (a instanceof Double && b instanceof Double) {
            return ((Double) a).doubleValue() == ((Double) b).doubleValue();
        }
        return a == b;
    }

    public static Object rawlen(Object v) {
        if (v instanceof String) {
            return Double.valueOf(((String) v).length());
        }
        if (v instanceof LuaTable) {
            return Double.valueOf(((LuaTable) v).length());
        }
        throw new LuaError("bad argument #1 to 'rawlen' (table or string expected)");
    }

    /**
     * Table constructor: rows of {key, value}. A null key appends to the
     * array part; the {@link #EXPAND} key expands a multiple-result value.
     */
    public static LuaTable table(Object[][] entries) {
        LuaTable t = new LuaTable();
        // Lua numbers list fields 1, 2, 3... in source order regardless of
        // what is stored: {nil, 2} is {[1]=nil, [2]=2} and keeps a hole, and
        // {[1]="x", "y"} assigns the list field to index 1.  A running
        // counter (not the table length) is the only correct way to do this.
        int pos = 0;
        for (int i = 0; i < entries.length; i++) {
            Object key = entries[i][0];
            Object value = entries[i][1];
            if (key == null) {
                pos++;
                t.put(Double.valueOf(pos), value);
            } else if (key == EXPAND) {
                Object[] vals = value instanceof Object[] ? (Object[]) value : new Object[] {value};
                for (int j = 0; j < vals.length; j++) {
                    pos++;
                    t.put(Double.valueOf(pos), vals[j]);
                }
            } else {
                t.put(key, value);
            }
        }
        return t;
    }

    // =====================================================================
    // Calling
    // =====================================================================

    /** Call any callable Lua value, honouring __call. */
    public static Object[] call(Object f, Object[] args) {
        if (f instanceof LuaFunction) {
            return ((LuaFunction) f).invoke(args);
        }
        Object h = metamethod(f, "__call");
        if (h != null) {
            Object[] full = new Object[args.length + 1];
            full[0] = f;
            System.arraycopy(args, 0, full, 1, args.length);
            return call(h, full);
        }
        throw new LuaError("attempt to call a " + type(f) + " value");
    }

    /** `obj:name(args...)`. */
    public static Object[] method(Object obj, String name, Object[] args) {
        Object f = index(obj, name);
        Object[] full = new Object[args.length + 1];
        full[0] = obj;
        System.arraycopy(args, 0, full, 1, args.length);
        return call(f, full);
    }

    /** Wrap a Java lambda as a Lua function. */
    public static LuaFunction fn(final LuaFunction body) {
        return body;
    }

    /** `LuaRuntime.global("print")`: a dynamic global lookup. */
    public static Object global(String name) {
        return GLOBALS.get(name);
    }

    // =====================================================================
    // Iteration protocol
    // =====================================================================

    /** Prepare the triple used by a generic for loop. */
    public static Object[] iterInit(Object... parts) {
        Object[] it = new Object[3];
        for (int i = 0; i < 3; i++) {
            it[i] = i < parts.length ? parts[i] : null;
        }
        return it;
    }

    /**
     * One generic-for step: calls the iterator and returns its results, or
     * null when the loop must stop (first result nil).
     */
    public static Object[] iterNext(Object[] it) {
        Object[] r = call(it[0], new Object[] {it[1], it[2]});
        if (r.length == 0 || r[0] == null) {
            return null;
        }
        it[2] = r[0];
        return r;
    }

    /** Test of a numeric for loop, with a Cell-held counter. */
    public static boolean numForTest(Object value, double limit, double step) {
        double v = ((Double) value).doubleValue();
        return step > 0 ? v <= limit : v >= limit;
    }

    /** Call a global by name: `print(x)` in Lua source. */
    public static Object[] std(String name, Object[] args) {
        return call(GLOBALS.get(name), args);
    }

    /** Call a member of a standard library table: `string.format(...)`. */
    public static Object[] std(String lib, String name, Object[] args) {
        Object t = GLOBALS.get(lib);
        if (t == null) {
            throw new LuaError("attempt to index a nil value (global '" + lib + "')");
        }
        return call(index(t, name), args);
    }

    /** Prepare a numeric for loop: returns {start, stop, step}. */
    public static Object[] forPrep(Object start, Object stop, Object step) {
        Double a = toNumber(start);
        Double b = toNumber(stop);
        Double c = toNumber(step);
        if (a == null) {
            throw new LuaError("'for' initial value must be a number");
        }
        if (b == null) {
            throw new LuaError("'for' limit must be a number");
        }
        if (c == null) {
            throw new LuaError("'for' step must be a number");
        }
        if (c.doubleValue() == 0) {
            throw new LuaError("'for' step is zero");
        }
        return new Object[] {a, b, c};
    }

    // =====================================================================
    // Standard library
    // =====================================================================

    /** The `string` library table (also used for string method syntax). */
    public static final LuaTable STRING_LIB = new LuaTable();
    public static final LuaTable TABLE_LIB = new LuaTable();
    public static final LuaTable MATH_LIB = new LuaTable();
    public static final LuaTable OS_LIB = new LuaTable();
    public static final LuaTable IO_LIB = new LuaTable();
    public static final LuaTable COROUTINE_LIB = new LuaTable();
    public static final LuaTable UTF8_LIB = new LuaTable();

    private static void reg(LuaTable lib, String name, LuaFunction f) {
        lib.put(name, f);
    }

    private static LuaFunction nat(final NativeBody body) {
        return new LuaFunction() {
            @Override
            public Object[] invoke(Object[] args) {
                return body.apply(args);
            }
        };
    }

    /** Implementation of a native (Java) Lua function. */
    public interface NativeBody {
        Object[] apply(Object[] args);
    }

    private static Object arg(Object[] a, int i) {
        return i < a.length ? a[i] : null;
    }

    private static String checkString(Object[] a, int i, String fname) {
        Object v = arg(a, i);
        if (v instanceof String) {
            return (String) v;
        }
        if (v instanceof Double) {
            return numberToString(((Double) v).doubleValue());
        }
        throw new LuaError("bad argument #" + (i + 1) + " to '" + fname
                + "' (string expected, got " + type(v) + ")");
    }

    private static double checkNumber(Object[] a, int i, String fname) {
        Double d = toNumber(arg(a, i));
        if (d == null) {
            throw new LuaError("bad argument #" + (i + 1) + " to '" + fname
                    + "' (number expected, got " + type(arg(a, i)) + ")");
        }
        return d.doubleValue();
    }

    private static LuaTable checkTable(Object[] a, int i, String fname) {
        Object v = arg(a, i);
        if (!(v instanceof LuaTable)) {
            throw new LuaError("bad argument #" + (i + 1) + " to '" + fname
                    + "' (table expected, got " + type(v) + ")");
        }
        return (LuaTable) v;
    }

    private static int intLen(Object v) {
        return (int) ((Double) len(v)).doubleValue();
    }

    private static int optInt(Object[] a, int i, int def, String fname) {
        if (i >= a.length || a[i] == null) {
            return def;
        }
        return (int) checkNumber(a, i, fname);
    }

    private static LuaFunction checkFunction(Object[] a, int i, String fname) {
        Object v = arg(a, i);
        if (!(v instanceof LuaFunction)) {
            throw new LuaError("bad argument #" + (i + 1) + " to '" + fname
                    + "' (function expected, got " + type(v) + ")");
        }
        return (LuaFunction) v;
    }

    private static LuaCoroutine checkCoroutine(Object[] a, int i, String fname) {
        Object v = arg(a, i);
        if (!(v instanceof LuaCoroutine)) {
            throw new LuaError("bad argument #" + (i + 1) + " to '" + fname
                    + "' (coroutine expected, got " + type(v) + ")");
        }
        return (LuaCoroutine) v;
    }

    static {
        installStdlib();
    }

    private static void installStdlib() {
        // ---- base ------------------------------------------------------
        reg(GLOBALS, "print", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < a.length; i++) {
                    if (i > 0) {
                        sb.append('\t');
                    }
                    sb.append(toLuaString(a[i]));
                }
                System.out.println(sb.toString());
                return new Object[0];
            }
        }));
        reg(GLOBALS, "type", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {type(arg(a, 0))};
            }
        }));
        reg(GLOBALS, "tostring", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {toLuaString(arg(a, 0))};
            }
        }));
        reg(GLOBALS, "tonumber", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {tonumber(arg(a, 0), arg(a, 1))};
            }
        }));
        reg(GLOBALS, "error", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                throw new LuaError(arg(a, 0));
            }
        }));
        reg(GLOBALS, "assert", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                if (!truthy(arg(a, 0))) {
                    throw new LuaError(a.length > 1 ? a[1] : "assertion failed!");
                }
                return a;
            }
        }));
        reg(GLOBALS, "pcall", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                try {
                    Object[] rest = a.length > 1
                            ? Arrays.copyOfRange(a, 1, a.length) : new Object[0];
                    Object[] r = call(arg(a, 0), rest);
                    Object[] out = new Object[r.length + 1];
                    out[0] = Boolean.TRUE;
                    System.arraycopy(r, 0, out, 1, r.length);
                    return out;
                } catch (LuaError e) {
                    return new Object[] {Boolean.FALSE, e.value};
                } catch (StackOverflowError e) {
                    return new Object[] {Boolean.FALSE, "stack overflow"};
                } catch (RuntimeException e) {
                    return new Object[] {Boolean.FALSE, String.valueOf(e)};
                }
            }
        }));
        reg(GLOBALS, "xpcall", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaFunction f = checkFunction(a, 0, "xpcall");
                LuaFunction handler = checkFunction(a, 1, "xpcall");
                Object[] rest = a.length > 2
                        ? Arrays.copyOfRange(a, 2, a.length) : new Object[0];
                try {
                    Object[] r = f.invoke(rest);
                    Object[] out = new Object[r.length + 1];
                    out[0] = Boolean.TRUE;
                    System.arraycopy(r, 0, out, 1, r.length);
                    return out;
                } catch (LuaError e) {
                    return new Object[] {Boolean.FALSE, one(handler.invoke(new Object[] {e.value}))};
                } catch (RuntimeException e) {
                    return new Object[] {Boolean.FALSE, one(handler.invoke(new Object[] {String.valueOf(e)}))};
                }
            }
        }));
        reg(GLOBALS, "select", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                Object n = arg(a, 0);
                if ("#".equals(n)) {
                    return new Object[] {Double.valueOf(Math.max(0, a.length - 1))};
                }
                int idx = (int) asNumber(n, "select");
                int count = a.length - 1;
                if (idx < 0) {
                    idx = count + idx + 1;
                }
                if (idx < 1) {
                    throw new LuaError("bad argument #1 to 'select' (index out of range)");
                }
                ArrayList<Object> out = new ArrayList<Object>();
                for (int i = idx; i <= count; i++) {
                    out.add(a[i]);
                }
                return out.toArray();
            }
        }));
        reg(GLOBALS, "next", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "next");
                Object[] pair = t.nextPair(arg(a, 1));
                if (pair == null) {
                    return new Object[] {null};
                }
                return pair;
            }
        }));
        reg(GLOBALS, "pairs", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                Object t = arg(a, 0);
                if (t == null) {
                    throw new LuaError("bad argument #1 to 'pairs' (table expected, got nil)");
                }
                Object h = metamethod(t, "__pairs");
                if (h != null) {
                    return call(h, new Object[] {t});
                }
                checkTable(a, 0, "pairs");
                return new Object[] {GLOBALS.get("next"), t, null};
            }
        }));
        reg(GLOBALS, "ipairs", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                checkTable(a, 0, "ipairs");
                return new Object[] {IPAIRS_ITER, a[0], Double.valueOf(0)};
            }
        }));
        reg(GLOBALS, "rawget", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {rawget(arg(a, 0), arg(a, 1))};
            }
        }));
        reg(GLOBALS, "rawset", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {rawset(arg(a, 0), arg(a, 1), arg(a, 2))};
            }
        }));
        reg(GLOBALS, "rawequal", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Boolean.valueOf(rawequal(arg(a, 0), arg(a, 1)))};
            }
        }));
        reg(GLOBALS, "rawlen", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {rawlen(arg(a, 0))};
            }
        }));
        reg(GLOBALS, "setmetatable", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {setmetatable(arg(a, 0), arg(a, 1))};
            }
        }));
        reg(GLOBALS, "getmetatable", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {getmetatable(arg(a, 0))};
            }
        }));
        GLOBALS.put("_G", GLOBALS);
        GLOBALS.put("_VERSION", "Lua 5.4");

        // ---- string ----------------------------------------------------
        reg(STRING_LIB, "format", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String fmt = checkString(a, 0, "format");
                return new Object[] {format(fmt, Arrays.copyOfRange(a, 1, a.length))};
            }
        }));
        reg(STRING_LIB, "rep", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "rep");
                int n = (int) checkNumber(a, 1, "rep");
                String sep = a.length > 2 && a[2] != null ? checkString(a, 2, "rep") : "";
                if (n <= 0) {
                    return new Object[] {""};
                }
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < n; i++) {
                    if (i > 0) {
                        sb.append(sep);
                    }
                    sb.append(s);
                }
                return new Object[] {sb.toString()};
            }
        }));
        reg(STRING_LIB, "sub", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {sub(checkString(a, 0, "sub"),
                        (int) checkNumber(a, 1, "sub"), optInt(a, 2, -1, "sub"))};
            }
        }));
        reg(STRING_LIB, "len", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(checkString(a, 0, "len").length())};
            }
        }));
        reg(STRING_LIB, "upper", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {checkString(a, 0, "upper").toUpperCase(Locale.ROOT)};
            }
        }));
        reg(STRING_LIB, "lower", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {checkString(a, 0, "lower").toLowerCase(Locale.ROOT)};
            }
        }));
        reg(STRING_LIB, "reverse", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {new StringBuilder(checkString(a, 0, "reverse")).reverse().toString()};
            }
        }));
        reg(STRING_LIB, "byte", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "byte");
                int i = optInt(a, 1, 1, "byte");
                int j = optInt(a, 2, i, "byte");
                int[] range = stringRange(s.length(), i, j);
                if (range == null) {
                    return new Object[0];
                }
                ArrayList<Object> out = new ArrayList<Object>();
                for (int k = range[0]; k <= range[1]; k++) {
                    out.add(Double.valueOf(s.charAt(k - 1)));
                }
                return out.toArray();
            }
        }));
        reg(STRING_LIB, "char", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < a.length; i++) {
                    sb.append((char) (int) checkNumber(a, i, "char"));
                }
                return new Object[] {sb.toString()};
            }
        }));
        reg(STRING_LIB, "find", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "find");
                String p = checkString(a, 1, "find");
                int init = optInt(a, 2, 1, "find");
                boolean plain = truthy(arg(a, 3));
                int start = normalizeIndex(s.length(), init);
                if (plain) {
                    int idx = s.indexOf(p, Math.max(0, start - 1));
                    if (idx < 0) {
                        return new Object[] {null};
                    }
                    return new Object[] {Double.valueOf(idx + 1), Double.valueOf(idx + p.length())};
                }
                Matcher m = new Matcher(s, p);
                int end = m.find(start - 1);
                if (end < 0) {
                    return new Object[] {null};
                }
                ArrayList<Object> out = new ArrayList<Object>();
                out.add(Double.valueOf(m.matchStart + 1));
                out.add(Double.valueOf(end));
                if (m.level > 0) {
                    m.pushCaptures(out, end);
                }
                return out.toArray();
            }
        }));
        reg(STRING_LIB, "match", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "match");
                String p = checkString(a, 1, "match");
                int init = optInt(a, 2, 1, "match");
                Matcher m = new Matcher(s, p);
                int end = m.find(normalizeIndex(s.length(), init) - 1);
                if (end < 0) {
                    return new Object[] {null};
                }
                ArrayList<Object> out = new ArrayList<Object>();
                m.pushCaptures(out, end);
                return out.toArray();
            }
        }));
        reg(STRING_LIB, "gmatch", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                final String s = checkString(a, 0, "gmatch");
                final String p = checkString(a, 1, "gmatch");
                final int[] pos = {0};
                return new Object[] {nat(new NativeBody() {
                    @Override
                    public Object[] apply(Object[] ignored) {
                        Matcher m = new Matcher(s, p);
                        m.anchorAllowed = false;
                        int start = pos[0];
                        int end = m.find(start);
                        if (end < 0) {
                            return new Object[] {null};
                        }
                        pos[0] = end > m.matchStart ? end : m.matchStart + 1;
                        ArrayList<Object> out = new ArrayList<Object>();
                        m.pushCaptures(out, end);
                        return out.toArray();
                    }
                })};
            }
        }));
        reg(STRING_LIB, "gsub", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return gsub(a);
            }
        }));

        // ---- table -----------------------------------------------------
        reg(TABLE_LIB, "insert", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "insert");
                int n = intLen(t);
                if (a.length == 2) {
                    t.put(Double.valueOf(n + 1), a[1]);
                } else {
                    int pos = (int) checkNumber(a, 1, "insert");
                    if (pos < 1 || pos > n + 1) {
                        throw new LuaError("bad argument #2 to 'insert' (position out of bounds)");
                    }
                    for (int i = n; i >= pos; i--) {
                        t.put(Double.valueOf(i + 1), t.get(Double.valueOf(i)));
                    }
                    t.put(Double.valueOf(pos), a[2]);
                }
                return new Object[0];
            }
        }));
        reg(TABLE_LIB, "remove", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "remove");
                int n = intLen(t);
                int pos = optInt(a, 1, n, "remove");
                if (n == 0) {
                    return new Object[] {null};
                }
                if (pos < 1 || pos > n) {
                    return new Object[] {null};
                }
                Object removed = t.get(Double.valueOf(pos));
                for (int i = pos; i < n; i++) {
                    t.put(Double.valueOf(i), t.get(Double.valueOf(i + 1)));
                }
                t.put(Double.valueOf(n), null);
                return new Object[] {removed};
            }
        }));
        reg(TABLE_LIB, "concat", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "concat");
                String sep = a.length > 1 && a[1] != null ? checkString(a, 1, "concat") : "";
                int i = optInt(a, 2, 1, "concat");
                int j = optInt(a, 3, intLen(t), "concat");
                StringBuilder sb = new StringBuilder();
                for (int k = i; k <= j; k++) {
                    if (k > i) {
                        sb.append(sep);
                    }
                    sb.append(toLuaString(t.get(Double.valueOf(k))));
                }
                return new Object[] {sb.toString()};
            }
        }));
        reg(TABLE_LIB, "sort", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "sort");
                final Object cmp = arg(a, 1);
                int n = intLen(t);
                ArrayList<Object> items = new ArrayList<Object>();
                for (int i = 1; i <= n; i++) {
                    items.add(t.get(Double.valueOf(i)));
                }
                java.util.Collections.sort(items, new java.util.Comparator<Object>() {
                    @Override
                    public int compare(Object x, Object y) {
                        boolean less = cmp == null ? lt(x, y)
                                : truthy(one(call(cmp, new Object[] {x, y})));
                        if (less) {
                            return -1;
                        }
                        boolean greater = cmp == null ? lt(y, x)
                                : truthy(one(call(cmp, new Object[] {y, x})));
                        return greater ? 1 : 0;
                    }
                });
                for (int i = 0; i < items.size(); i++) {
                    t.put(Double.valueOf(i + 1), items.get(i));
                }
                return new Object[0];
            }
        }));
        reg(TABLE_LIB, "unpack", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "unpack");
                int i = optInt(a, 1, 1, "unpack");
                int j = optInt(a, 2, intLen(t), "unpack");
                ArrayList<Object> out = new ArrayList<Object>();
                for (int k = i; k <= j; k++) {
                    out.add(t.get(Double.valueOf(k)));
                }
                return out.toArray();
            }
        }));
        reg(TABLE_LIB, "pack", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = new LuaTable();
                for (int i = 0; i < a.length; i++) {
                    t.put(Double.valueOf(i + 1), a[i]);
                }
                t.put("n", Double.valueOf(a.length));
                return new Object[] {t};
            }
        }));
        reg(TABLE_LIB, "maxn", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable t = checkTable(a, 0, "maxn");
                double max = 0;
                for (Object k : t.keys()) {
                    Double d = toNumber(k);
                    if (d != null && d.doubleValue() > max) {
                        max = d.doubleValue();
                    }
                }
                return new Object[] {Double.valueOf(max)};
            }
        }));
        reg(TABLE_LIB, "move", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaTable src = checkTable(a, 0, "move");
                int f = (int) checkNumber(a, 1, "move");
                int e = (int) checkNumber(a, 2, "move");
                int t = (int) checkNumber(a, 3, "move");
                LuaTable dst = a.length > 4 && a[4] != null
                        ? checkTable(a, 4, "move") : src;
                if (e >= f) {
                    if (t > f && t <= e) {
                        for (int i = e; i >= f; i--) {
                            dst.put(Double.valueOf(t + i - f), src.get(Double.valueOf(i)));
                        }
                    } else {
                        for (int i = f; i <= e; i++) {
                            dst.put(Double.valueOf(t + i - f), src.get(Double.valueOf(i)));
                        }
                    }
                }
                return new Object[] {dst};
            }
        }));
        GLOBALS.put("unpack", TABLE_LIB.get("unpack"));
        GLOBALS.put("string", STRING_LIB);
        GLOBALS.put("table", TABLE_LIB);

        // ---- math ------------------------------------------------------
        reg(MATH_LIB, "floor", nat(unary("floor")));
        reg(MATH_LIB, "ceil", nat(unary("ceil")));
        reg(MATH_LIB, "abs", nat(unary("abs")));
        reg(MATH_LIB, "sqrt", nat(unary("sqrt")));
        reg(MATH_LIB, "exp", nat(unary("exp")));
        reg(MATH_LIB, "sin", nat(unary("sin")));
        reg(MATH_LIB, "cos", nat(unary("cos")));
        reg(MATH_LIB, "tan", nat(unary("tan")));
        reg(MATH_LIB, "asin", nat(unary("asin")));
        reg(MATH_LIB, "acos", nat(unary("acos")));
        reg(MATH_LIB, "log", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                double x = checkNumber(a, 0, "log");
                double base = a.length > 1 && a[1] != null ? checkNumber(a, 1, "log") : 0;
                if (base == 0) {
                    return new Object[] {Double.valueOf(Math.log(x))};
                }
                return new Object[] {Double.valueOf(Math.log(x) / Math.log(base))};
            }
        }));
        reg(MATH_LIB, "deg", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(Math.toDegrees(checkNumber(a, 0, "deg")))};
            }
        }));
        reg(MATH_LIB, "rad", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(Math.toRadians(checkNumber(a, 0, "rad")))};
            }
        }));
        reg(MATH_LIB, "min", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                double best = checkNumber(a, 0, "min");
                for (int i = 1; i < a.length; i++) {
                    best = Math.min(best, checkNumber(a, i, "min"));
                }
                return new Object[] {Double.valueOf(best)};
            }
        }));
        reg(MATH_LIB, "max", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                double best = checkNumber(a, 0, "max");
                for (int i = 1; i < a.length; i++) {
                    best = Math.max(best, checkNumber(a, i, "max"));
                }
                return new Object[] {Double.valueOf(best)};
            }
        }));
        reg(MATH_LIB, "fmod", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(checkNumber(a, 0, "fmod") % checkNumber(a, 1, "fmod"))};
            }
        }));
        reg(MATH_LIB, "modf", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                double x = checkNumber(a, 0, "modf");
                double ip = x >= 0 ? Math.floor(x) : Math.ceil(x);
                return new Object[] {Double.valueOf(ip), Double.valueOf(x - ip)};
            }
        }));
        reg(MATH_LIB, "pow", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(Math.pow(checkNumber(a, 0, "pow"), checkNumber(a, 1, "pow")))};
            }
        }));
        reg(MATH_LIB, "random", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                if (a.length == 0) {
                    return new Object[] {Double.valueOf(RNG.nextDouble())};
                }
                int lo = 1;
                int hi = (int) checkNumber(a, 0, "random");
                if (a.length > 1) {
                    lo = (int) checkNumber(a, 0, "random");
                    hi = (int) checkNumber(a, 1, "random");
                }
                if (lo > hi) {
                    throw new LuaError("bad argument to 'random' (interval is empty)");
                }
                return new Object[] {Double.valueOf(lo + RNG.nextInt(hi - lo + 1))};
            }
        }));
        reg(MATH_LIB, "randomseed", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                RNG.setSeed((long) checkNumber(a, 0, "randomseed"));
                return new Object[0];
            }
        }));
        MATH_LIB.put("pi", Double.valueOf(Math.PI));
        MATH_LIB.put("huge", Double.valueOf(Double.POSITIVE_INFINITY));
        MATH_LIB.put("maxinteger", Double.valueOf(9007199254740992.0));
        MATH_LIB.put("mininteger", Double.valueOf(-9007199254740992.0));
        reg(MATH_LIB, "tointeger", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                Double d = toNumber(arg(a, 0));
                if (d == null || d.doubleValue() != Math.rint(d.doubleValue())) {
                    return new Object[] {null};
                }
                return new Object[] {d};
            }
        }));
        reg(MATH_LIB, "type", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                Object v = arg(a, 0);
                if (!(v instanceof Double)) {
                    return new Object[] {null};
                }
                double d = ((Double) v).doubleValue();
                return new Object[] {d == Math.rint(d) && !Double.isInfinite(d)
                        ? "integer" : "float"};
            }
        }));
        GLOBALS.put("math", MATH_LIB);

        // ---- os / io ---------------------------------------------------
        reg(OS_LIB, "time", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(System.currentTimeMillis() / 1000.0)};
            }
        }));
        reg(OS_LIB, "clock", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(System.nanoTime() / 1e9)};
            }
        }));
        reg(OS_LIB, "date", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String fmt = a.length > 0 && a[0] != null ? checkString(a, 0, "date") : "%c";
                long seconds = a.length > 1 && a[1] != null
                        ? (long) checkNumber(a, 1, "date") : System.currentTimeMillis() / 1000;
                return new Object[] {strftime(fmt, seconds)};
            }
        }));
        reg(OS_LIB, "difftime", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Double.valueOf(checkNumber(a, 0, "difftime") - checkNumber(a, 1, "difftime"))};
            }
        }));
        GLOBALS.put("os", OS_LIB);
        reg(IO_LIB, "write", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < a.length; i++) {
                    sb.append(toLuaString(a[i]));
                }
                System.out.print(sb.toString());
                return new Object[] {Double.valueOf(1)};
            }
        }));
        GLOBALS.put("io", IO_LIB);

        // ---- os: the parts that do not need a shell --------------------
        reg(OS_LIB, "getenv", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {System.getenv(checkString(a, 0, "getenv"))};
            }
        }));
        reg(OS_LIB, "remove", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                java.io.File f = new java.io.File(checkString(a, 0, "remove"));
                try {
                    if (f.delete()) {
                        return new Object[] {Boolean.TRUE};
                    }
                    return new Object[] {null, f.exists()
                            ? "cannot remove file" : "No such file or directory"};
                } catch (SecurityException e) {
                    return new Object[] {null, String.valueOf(e)};
                }
            }
        }));
        reg(OS_LIB, "rename", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                java.io.File from = new java.io.File(checkString(a, 0, "rename"));
                java.io.File to = new java.io.File(checkString(a, 1, "rename"));
                try {
                    if (from.renameTo(to)) {
                        return new Object[] {Boolean.TRUE};
                    }
                    return new Object[] {null, "cannot rename file"};
                } catch (SecurityException e) {
                    return new Object[] {null, String.valueOf(e)};
                }
            }
        }));
        reg(OS_LIB, "tmpname", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                try {
                    java.io.File f = java.io.File.createTempFile("lua", ".tmp");
                    f.deleteOnExit();
                    return new Object[] {f.getAbsolutePath()};
                } catch (java.io.IOException e) {
                    throw new LuaError("cannot create temporary file: " + e);
                }
            }
        }));

        // ---- coroutine -------------------------------------------------
        reg(COROUTINE_LIB, "create", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {new LuaCoroutine(checkFunction(a, 0, "create"))};
            }
        }));
        reg(COROUTINE_LIB, "resume", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaCoroutine co = checkCoroutine(a, 0, "resume");
                Object[] rest = a.length > 1
                        ? Arrays.copyOfRange(a, 1, a.length) : new Object[0];
                return co.resume(rest);
            }
        }));
        reg(COROUTINE_LIB, "yield", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaCoroutine co = LuaCoroutine.current();
                if (co == null) {
                    throw new LuaError("attempt to yield from outside a coroutine");
                }
                return co.yieldValues(a);
            }
        }));
        reg(COROUTINE_LIB, "wrap", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                final LuaCoroutine co = new LuaCoroutine(checkFunction(a, 0, "wrap"));
                return new Object[] {new LuaFunction() {
                    @Override
                    public Object[] invoke(Object[] args) {
                        Object[] r = co.resume(args);
                        if (!truthy(r[0])) {
                            throw new LuaError(r.length > 1
                                    ? r[1] : "cannot resume dead coroutine");
                        }
                        Object[] out = new Object[r.length - 1];
                        System.arraycopy(r, 1, out, 0, out.length);
                        return out;
                    }
                }};
            }
        }));
        reg(COROUTINE_LIB, "status", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {checkCoroutine(a, 0, "status").status()};
            }
        }));
        reg(COROUTINE_LIB, "running", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                LuaCoroutine co = LuaCoroutine.current();
                return new Object[] {co, Boolean.valueOf(co == null)};
            }
        }));
        reg(COROUTINE_LIB, "isyieldable", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Boolean.valueOf(LuaCoroutine.current() != null)};
            }
        }));
        reg(COROUTINE_LIB, "close", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                return new Object[] {Boolean.valueOf(
                        checkCoroutine(a, 0, "close").close())};
            }
        }));
        GLOBALS.put("coroutine", COROUTINE_LIB);

        // ---- utf8 (works on code points: strings are Java strings) ------
        reg(UTF8_LIB, "char", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < a.length; i++) {
                    sb.appendCodePoint((int) checkNumber(a, i, "char"));
                }
                return new Object[] {sb.toString()};
            }
        }));
        reg(UTF8_LIB, "len", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "len");
                int total = s.codePointCount(0, s.length());
                int i = normalizeIndex(total, optInt(a, 1, 1, "len"));
                int j = a.length > 2 && a[2] != null
                        ? normalizeIndex(total, optInt(a, 2, total, "len")) : total;
                if (i < 1 || i > total + 1 || j > total) {
                    return new Object[] {null, Double.valueOf(Math.max(0, i))};
                }
                return new Object[] {Double.valueOf(Math.max(0, j - i + 1))};
            }
        }));
        reg(UTF8_LIB, "codepoint", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "codepoint");
                int total = s.codePointCount(0, s.length());
                int i = normalizeIndex(total, optInt(a, 1, 1, "codepoint"));
                int j = a.length > 2 && a[2] != null
                        ? normalizeIndex(total, optInt(a, 2, i, "codepoint")) : i;
                java.util.ArrayList<Object> out = new java.util.ArrayList<Object>();
                for (int k = i; k <= j; k++) {
                    if (k < 1 || k > total) {
                        break;
                    }
                    out.add(Double.valueOf(s.codePointAt(s.offsetByCodePoints(0, k - 1))));
                }
                return out.toArray();
            }
        }));
        reg(UTF8_LIB, "offset", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                String s = checkString(a, 0, "offset");
                int n = (int) checkNumber(a, 1, "offset");
                int total = s.codePointCount(0, s.length());
                int i;
                if (a.length > 2 && a[2] != null) {
                    i = normalizeIndex(total, (int) checkNumber(a, 2, "offset"));
                } else {
                    i = n >= 0 ? 1 : total + 1;
                }
                int pos;
                if (n > 0) {
                    pos = i + n - 1;
                } else if (n == 0) {
                    return new Object[] {i >= 1 && i <= total
                            ? Double.valueOf(i) : null};
                } else {
                    pos = i + n;
                }
                return new Object[] {pos >= 1 && pos <= total + 1
                        ? Double.valueOf(pos) : null};
            }
        }));
        reg(UTF8_LIB, "codes", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                final String s = checkString(a, 0, "codes");
                final int total = s.codePointCount(0, s.length());
                LuaFunction iter = nat(new NativeBody() {
                    @Override
                    public Object[] apply(Object[] it) {
                        int pos = (int) asNumber(it[1], "codes") + 1;
                        if (pos > total) {
                            return new Object[] {null};
                        }
                        int idx = s.offsetByCodePoints(0, pos - 1);
                        return new Object[] {Double.valueOf(pos),
                                Double.valueOf(s.codePointAt(idx))};
                    }
                });
                return new Object[] {iter, s, Double.valueOf(0)};
            }
        }));
        UTF8_LIB.put("charpattern", ".");
        GLOBALS.put("utf8", UTF8_LIB);

        reg(GLOBALS, "collectgarbage", nat(new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                System.gc();
                return new Object[] {Double.valueOf(0)};
            }
        }));
    }

    private static NativeBody unary(final String name) {
        return new NativeBody() {
            @Override
            public Object[] apply(Object[] a) {
                double x = checkNumber(a, 0, name);
                if ("floor".equals(name)) {
                    return new Object[] {Double.valueOf(Math.floor(x))};
                }
                if ("ceil".equals(name)) {
                    return new Object[] {Double.valueOf(Math.ceil(x))};
                }
                if ("abs".equals(name)) {
                    return new Object[] {Double.valueOf(Math.abs(x))};
                }
                if ("sqrt".equals(name)) {
                    return new Object[] {Double.valueOf(Math.sqrt(x))};
                }
                if ("exp".equals(name)) {
                    return new Object[] {Double.valueOf(Math.exp(x))};
                }
                if ("sin".equals(name)) {
                    return new Object[] {Double.valueOf(Math.sin(x))};
                }
                if ("cos".equals(name)) {
                    return new Object[] {Double.valueOf(Math.cos(x))};
                }
                if ("tan".equals(name)) {
                    return new Object[] {Double.valueOf(Math.tan(x))};
                }
                if ("asin".equals(name)) {
                    return new Object[] {Double.valueOf(Math.asin(x))};
                }
                return new Object[] {Double.valueOf(Math.acos(x))};
            }
        };
    }

    private static final LuaFunction IPAIRS_ITER = nat(new NativeBody() {
        @Override
        public Object[] apply(Object[] a) {
            Object t = a[0];
            double i = asNumber(a[1], "ipairs") + 1;
            Object v = index(t, Double.valueOf(i));
            if (v == null) {
                return new Object[] {null};
            }
            return new Object[] {Double.valueOf(i), v};
        }
    });

    // =====================================================================
    // string library helpers
    // =====================================================================

    private static int normalizeIndex(int length, int i) {
        if (i > 0) {
            return Math.min(i, length + 1);
        }
        if (i == 0) {
            return 1;
        }
        return Math.max(length + i + 1, 1);
    }

    private static int[] stringRange(int length, int i, int j) {
        if (i < 0) {
            i = length + i + 1;
        }
        if (j < 0) {
            j = length + j + 1;
        }
        i = Math.max(i, 1);
        j = Math.min(j, length);
        if (i > j) {
            return null;
        }
        return new int[] {i, j};
    }

    /** `string.sub`. */
    public static String sub(String s, int i, int j) {
        int[] r = stringRange(s.length(), i, j);
        return r == null ? "" : s.substring(r[0] - 1, r[1]);
    }

    /** `string.format`, including %q and Lua number formatting. */
    public static String format(String fmt, Object[] args) {
        StringBuilder out = new StringBuilder();
        int argi = 0;
        int i = 0;
        int n = fmt.length();
        while (i < n) {
            char c = fmt.charAt(i++);
            if (c != '%') {
                out.append(c);
                continue;
            }
            if (i < n && fmt.charAt(i) == '%') {
                out.append('%');
                i++;
                continue;
            }
            StringBuilder spec = new StringBuilder("%");
            while (i < n && "-+ #0".indexOf(fmt.charAt(i)) >= 0) {
                spec.append(fmt.charAt(i++));
            }
            int width = -1;
            int precision = -1;
            while (i < n && Character.isDigit(fmt.charAt(i))) {
                spec.append(fmt.charAt(i++));
            }
            if (i < n && fmt.charAt(i) == '.') {
                spec.append('.');
                i++;
                StringBuilder prec = new StringBuilder();
                while (i < n && Character.isDigit(fmt.charAt(i))) {
                    prec.append(fmt.charAt(i++));
                }
                precision = prec.length() == 0 ? 0 : Integer.parseInt(prec.toString());
                spec.append(precision);
            }
            if (i >= n) {
                throw new LuaError("invalid conversion '%' to 'format'");
            }
            char conv = fmt.charAt(i++);
            Object value = argi < args.length ? args[argi] : null;
            switch (conv) {
                case 'd':
                case 'i':
                    out.append(String.format(Locale.ROOT, spec.toString() + "d",
                            (long) asNumber(value, "format")));
                    argi++;
                    break;
                case 'o':
                case 'x':
                case 'X':
                    out.append(String.format(Locale.ROOT, spec.toString() + conv,
                            (long) asNumber(value, "format")));
                    argi++;
                    break;
                case 'e':
                case 'E':
                case 'g':
                case 'G':
                    out.append(String.format(Locale.ROOT, spec.toString() + conv,
                            asNumber(value, "format")));
                    argi++;
                    break;
                case 'f': {
                    double number = asNumber(value, "format");
                    int digits = precision >= 0 ? precision : 6;
                    if (Double.isFinite(number)) {
                        number = new java.math.BigDecimal(number)
                                .setScale(digits, java.math.RoundingMode.HALF_EVEN)
                                .doubleValue();
                    }
                    out.append(String.format(Locale.ROOT, spec.toString() + "f", number));
                    argi++;
                    break;
                }
                case 'a':
                case 'A':
                    out.append(String.format(Locale.ROOT, spec.toString() + "a",
                            asNumber(value, "format")));
                    argi++;
                    break;
                case 'c':
                    out.append((char) (int) asNumber(value, "format"));
                    argi++;
                    break;
                case 's': {
                    String s = toLuaString(value);
                    if (precision >= 0 && s.length() > precision) {
                        s = s.substring(0, precision);
                    }
                    out.append(String.format(Locale.ROOT, spec.toString() + "s", s));
                    argi++;
                    break;
                }
                case 'q':
                    out.append(quote(value));
                    argi++;
                    break;
                default:
                    throw new LuaError("invalid conversion '%" + conv + "' to 'format'");
            }
        }
        return out.toString();
    }

    /** `string.format("%q", v)`: a Lua-readable literal. */
    private static String quote(Object v) {
        String s = toLuaString(v);
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"':
                    sb.append("\\\"");
                    break;
                case '\\':
                    sb.append("\\\\");
                    break;
                case '\n':
                    sb.append('\\');
                    sb.append('\n');
                    break;
                case '\r':
                    sb.append("\\r");
                    break;
                case '\0':
                    sb.append("\\0");
                    break;
                default:
                    if (c < 32 || c == 127) {
                        sb.append(String.format(Locale.ROOT, "\\%d", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        return sb.append('"').toString();
    }

    private static Object[] gsub(Object[] a) {
        String s = checkString(a, 0, "gsub");
        String p = checkString(a, 1, "gsub");
        Object repl = arg(a, 2);
        int max = a.length > 3 && a[3] != null ? (int) checkNumber(a, 3, "gsub") : Integer.MAX_VALUE;
        StringBuilder out = new StringBuilder();
        int pos = 0;
        int count = 0;
        while (count < max && pos <= s.length()) {
            Matcher m = new Matcher(s, p);
            m.anchorAllowed = pos == 0;
            int end = m.find(pos);
            if (end < 0) {
                break;
            }
            count++;
            Object replacement;
            if (repl instanceof String) {
                String r = (String) repl;
                StringBuilder rb = new StringBuilder();
                for (int i = 0; i < r.length(); i++) {
                    char c = r.charAt(i);
                    if (c == '%' && i + 1 < r.length()) {
                        char d = r.charAt(i + 1);
                        if (d == '%') {
                            rb.append('%');
                            i++;
                            continue;
                        }
                        int cap = Character.isDigit(d) ? d - '0' : -1;
                        if (cap >= 0 && cap < m.capStart.length) {
                            rb.append(m.capture(cap));
                            i++;
                            continue;
                        }
                        throw new LuaError("invalid use of '%' in replacement string");
                    }
                    rb.append(c);
                }
                replacement = rb.toString();
            } else if (repl instanceof LuaTable) {
                Object key = m.level > 0 ? (Object) m.capture(1) : (Object) m.whole(end);
                replacement = ((LuaTable) repl).get(key);
            } else if (repl instanceof LuaFunction) {
                ArrayList<Object> args = new ArrayList<Object>();
                m.pushCaptures(args, end);
                replacement = one(((LuaFunction) repl).invoke(args.toArray()));
            } else {
                throw new LuaError("bad argument #3 to 'gsub' (string/function/table expected)");
            }
            if (!truthy(replacement)) {
                replacement = s.substring(m.matchStart, end);
            }
            out.append(s, pos, m.matchStart);
            out.append(toLuaString(replacement));
            if (end == m.matchStart) {
                if (pos < s.length()) {
                    out.append(s.charAt(pos));
                }
                pos++;
            } else {
                pos = end;
            }
        }
        if (pos < s.length()) {
            out.append(s.substring(pos));
        }
        return new Object[] {out.toString(), Double.valueOf(count)};
    }

    private static String strftime(String fmt, long seconds) {
        java.text.SimpleDateFormat f = new java.text.SimpleDateFormat(
                convertDateFormat(fmt), Locale.ROOT);
        f.setTimeZone(java.util.TimeZone.getDefault());
        return f.format(new java.util.Date(seconds * 1000L));
    }

    private static String convertDateFormat(String fmt) {
        StringBuilder out = new StringBuilder();
        for (int i = 0; i < fmt.length(); i++) {
            char c = fmt.charAt(i);
            if (c != '%' || i + 1 >= fmt.length()) {
                out.append(c);
                continue;
            }
            char d = fmt.charAt(++i);
            switch (d) {
                case 'Y':
                    out.append("yyyy");
                    break;
                case 'y':
                    out.append("yy");
                    break;
                case 'm':
                    out.append("MM");
                    break;
                case 'd':
                    out.append("dd");
                    break;
                case 'H':
                    out.append("HH");
                    break;
                case 'M':
                    out.append("mm");
                    break;
                case 'S':
                    out.append("ss");
                    break;
                case 'p':
                    out.append("a");
                    break;
                case 'A':
                    out.append("EEEE");
                    break;
                case 'a':
                    out.append("EEE");
                    break;
                case 'B':
                    out.append("MMMM");
                    break;
                case 'b':
                    out.append("MMM");
                    break;
                case 'c':
                    out.append("EEE MMM dd HH:mm:ss yyyy");
                    break;
                case 'x':
                    out.append("MM/dd/yy");
                    break;
                case 'X':
                    out.append("HH:mm:ss");
                    break;
                case 'j':
                    out.append("DDD");
                    break;
                case '%':
                    out.append('%');
                    break;
                default:
                    out.append(d);
            }
        }
        return out.toString();
    }
__PATTERN_ENGINE__
}
'''

_PATTERN = r'''
    // =====================================================================
    // Lua pattern matching (port of the match loop in lstrlib.c)
    // =====================================================================

    /** One match attempt, with capture state. */
    static final class Matcher {
        final String s;
        final String p;
        final int[] capStart = new int[32];
        final int[] capLen = new int[32];
        int level;
        int matchStart;
        boolean anchorAllowed = true;

        Matcher(String s, String p) {
            this.s = s;
            this.p = p;
        }

        private int patternStart() {
            return anchorAllowed && p.startsWith("^") ? 1 : 0;
        }

        /** Text of capture `index` (1-based); index 0 is the whole match. */
        String capture(int index) {
            if (index >= 1 && index <= level && capStart[index - 1] >= 0) {
                return s.substring(capStart[index - 1], capStart[index - 1] + capLen[index - 1]);
            }
            return "";
        }

        /** Text of the whole match, from its start to `end`. */
        String whole(int end) {
            return s.substring(matchStart, end);
        }

        /** Push every captured value; with no captures, push the whole match. */
        void pushCaptures(java.util.List<Object> out, int end) {
            if (level == 0) {
                out.add(whole(end));
                return;
            }
            for (int i = 0; i < level; i++) {
                out.add(capStart[i] >= 0
                        ? s.substring(capStart[i], capStart[i] + capLen[i]) : null);
            }
        }

        /**
         * Scan forward from `from` for the first match (anchored patterns only
         * try `from`). Returns the end offset, or -1; on success {@link #matchStart}
         * holds the start offset.
         */
        int find(int from) {
            int first = from < 0 ? 0 : from;
            int anchored = patternStart();
            for (int si = first; si <= s.length(); si++) {
                level = 0;
                int end = match(si, anchored);
                if (end >= 0) {
                    matchStart = si;
                    return end;
                }
                if (anchored > 0) {
                    break;
                }
            }
            return -1;
        }

        int match(int si, int pi) {
            int pp = pi == 0 ? patternStart() : pi;
            while (true) {
                if (pp >= p.length()) {
                    return si;
                }
                char c = p.charAt(pp);
                if (c == '(') {
                    if (pp + 1 < p.length() && p.charAt(pp + 1) == ')') {
                        if (level + 1 >= 32) {
                            throw new LuaError("too many captures");
                        }
                        capStart[level] = si;
                        capLen[level] = -1;
                        level++;
                        int res = match(si, pp + 2);
                        if (res >= 0) {
                            capLen[level - 1] = res - capStart[level - 1];
                        }
                        return res >= 0 ? res : fail();
                    }
                    if (level + 1 >= 32) {
                        throw new LuaError("too many captures");
                    }
                    capStart[level] = si;
                    capLen[level] = -1;
                    level++;
                    int res = match(si, pp + 1);
                    if (res < 0) {
                        level--;
                    }
                    return res;
                }
                if (c == ')') {
                    int l = level - 1;
                    while (l >= 0 && capLen[l] != -1) {
                        l--;
                    }
                    if (l < 0) {
                        throw new LuaError("invalid pattern capture");
                    }
                    capLen[l] = si - capStart[l];
                    int res = match(si, pp + 1);
                    if (res < 0) {
                        capLen[l] = -1;
                    }
                    return res >= 0 ? res : fail();
                }
                if (c == '$' && pp + 1 == p.length()) {
                    return si == s.length() ? si : fail();
                }
                if (c == '%' && pp + 1 < p.length()) {
                    char d = p.charAt(pp + 1);
                    if (d == 'b') {
                        if (pp + 3 >= p.length()) {
                            throw new LuaError("malformed pattern (missing arguments to '%b')");
                        }
                        char open = p.charAt(pp + 2);
                        char close = p.charAt(pp + 3);
                        if (si >= s.length() || s.charAt(si) != open) {
                            return fail();
                        }
                        int depth = 1;
                        int i = si + 1;
                        while (i < s.length()) {
                            if (s.charAt(i) == close) {
                                depth--;
                                if (depth == 0) {
                                    int res = match(i + 1, pp + 4);
                                    if (res >= 0) {
                                        return res;
                                    }
                                    return fail();
                                }
                            } else if (s.charAt(i) == open) {
                                depth++;
                            }
                            i++;
                        }
                        return fail();
                    }
                    if (d == 'f') {
                        if (pp + 2 >= p.length() || p.charAt(pp + 2) != '[') {
                            throw new LuaError("missing '[' after '%f' in pattern");
                        }
                        int ep = classEnd(pp + 2);
                        char prev = si == 0 ? '\0' : s.charAt(si - 1);
                        char cur = si < s.length() ? s.charAt(si) : '\0';
                        if (matchBracketClass(prev, p, pp + 2, ep - 1)
                                || !matchBracketClass(cur, p, pp + 2, ep - 1)) {
                            return fail();
                        }
                        pp = ep;
                        continue;
                    }
                    if (d >= '0' && d <= '9') {
                        int cap = d - '0';
                        String captured = capture(cap);
                        if (!s.startsWith(captured, si)) {
                            return fail();
                        }
                        si += captured.length();
                        pp += 2;
                        continue;
                    }
                }
                int ep = classEnd(pp);
                boolean m = si < s.length() && singleMatch(s.charAt(si), p, pp, ep);
                char suffix = ep < p.length() ? p.charAt(ep) : '\0';
                if (suffix == '?') {
                    if (m) {
                        int res = match(si + 1, ep + 1);
                        if (res >= 0) {
                            return res;
                        }
                    }
                    pp = ep + 1;
                    continue;
                }
                if (suffix == '+') {
                    return m ? maxExpand(si + 1, pp, ep) : fail();
                }
                if (suffix == '*') {
                    return maxExpand(si, pp, ep);
                }
                if (suffix == '-') {
                    return minExpand(si, pp, ep);
                }
                if (!m) {
                    return fail();
                }
                si++;
                pp = ep;
            }
        }

        private int fail() {
            return -1;
        }

        private int maxExpand(int si, int pp, int ep) {
            int i = 0;
            while (si + i < s.length() && singleMatch(s.charAt(si + i), p, pp, ep)) {
                i++;
            }
            while (i >= 0) {
                int res = match(si + i, ep + 1);
                if (res >= 0) {
                    return res;
                }
                i--;
            }
            return fail();
        }

        private int minExpand(int si, int pp, int ep) {
            while (true) {
                int res = match(si, ep + 1);
                if (res >= 0) {
                    return res;
                }
                if (si >= s.length() || !singleMatch(s.charAt(si), p, pp, ep)) {
                    return fail();
                }
                si++;
            }
        }

        private int classEnd(int pp) {
            char c = p.charAt(pp++);
            if (c == '%') {
                if (pp >= p.length()) {
                    throw new LuaError("malformed pattern (ends with '%')");
                }
                return pp + 1;
            }
            if (c == '[') {
                if (pp < p.length() && p.charAt(pp) == '^') {
                    pp++;
                }
                while (true) {
                    if (pp >= p.length()) {
                        throw new LuaError("malformed pattern (missing ']')");
                    }
                    char cc = p.charAt(pp++);
                    if (cc == '%' && pp < p.length()) {
                        pp++;
                    }
                    if (pp < p.length() && p.charAt(pp) == ']') {
                        break;
                    }
                    if (pp >= p.length()) {
                        throw new LuaError("malformed pattern (missing ']')");
                    }
                }
                return pp + 1;
            }
            return pp;
        }

        private boolean singleMatch(char c, String pat, int pp, int ep) {
            char pc = pat.charAt(pp);
            if (pc == '.') {
                return true;
            }
            if (pc == '%') {
                return matchClass(c, pat.charAt(pp + 1));
            }
            if (pc == '[') {
                return matchBracketClass(c, pat, pp, ep - 1);
            }
            return pc == c;
        }

        private boolean matchBracketClass(char c, String pat, int pp, int ec) {
            boolean sig = true;
            if (pat.charAt(pp + 1) == '^') {
                sig = false;
                pp++;
            }
            int i = pp + 1;
            while (i < ec) {
                char pc = pat.charAt(i);
                if (pc == '%') {
                    if (matchClass(c, pat.charAt(i + 1))) {
                        return sig;
                    }
                    i += 2;
                } else if (i + 2 < ec && pat.charAt(i + 1) == '-') {
                    if (pat.charAt(i) <= c && c <= pat.charAt(i + 2)) {
                        return sig;
                    }
                    i += 3;
                } else {
                    if (pc == c) {
                        return sig;
                    }
                    i++;
                }
            }
            return !sig;
        }

        private boolean matchClass(char c, char cl) {
            boolean res;
            char lower = Character.toLowerCase(cl);
            switch (lower) {
                case 'a':
                    res = Character.isLetter(c);
                    break;
                case 'c':
                    res = Character.isISOControl(c);
                    break;
                case 'd':
                    res = c >= '0' && c <= '9';
                    break;
                case 'g':
                    res = c > 32 && c < 127;
                    break;
                case 'l':
                    res = Character.isLowerCase(c);
                    break;
                case 'p':
                    res = (c >= '!' && c <= '/') || (c >= ':' && c <= '@')
                            || (c >= '[' && c <= '`') || (c >= '{' && c <= '~');
                    break;
                case 's':
                    res = c == ' ' || (c >= '\t' && c <= '\r');
                    break;
                case 'u':
                    res = Character.isUpperCase(c);
                    break;
                case 'w':
                    res = Character.isLetterOrDigit(c);
                    break;
                case 'x':
                    res = Character.digit(c, 16) >= 0;
                    break;
                default:
                    return cl == c;
            }
            if (Character.isUpperCase(cl)) {
                res = !res;
            }
            return res;
        }
    }
'''

_LUA_COROUTINE = r'''__PACKAGE_DECL__import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.BlockingQueue;

/**
 * A Lua coroutine, implemented on a real Java thread.
 *
 * Lua coroutines are stackful: `coroutine.yield` can happen anywhere inside
 * the body, including inside a helper or a Java callback. A transpiler cannot
 * suspend and resume an ordinary Java call stack, so each coroutine owns a
 * thread instead. `resume` hands arguments in and waits for the next yield or
 * the final return; `yield` hands values out and waits for the next resume.
 * The two one-slot queues are the only shared state, and every transition is
 * owned by one thread, so the values themselves need no lock.
 *
 * Threads are daemons: a suspended coroutine that is never resumed again does
 * not keep the JVM alive.
 */
public final class LuaCoroutine {
    private static final ThreadLocal<LuaCoroutine> CURRENT =
            new ThreadLocal<LuaCoroutine>();

    private final LuaFunction body;
    private final BlockingQueue<Object[]> inbox = new ArrayBlockingQueue<Object[]>(1);
    private final BlockingQueue<Object[]> outbox = new ArrayBlockingQueue<Object[]>(1);

    private Thread thread;
    private volatile String state = "suspended";
    private volatile boolean finished;
    private volatile boolean closed;
    private volatile boolean failed;
    private volatile Object failure;

    public LuaCoroutine(LuaFunction body) {
        this.body = body;
    }

    /** The coroutine running on this thread, or null on the main thread. */
    public static LuaCoroutine current() {
        return CURRENT.get();
    }

    public String status() {
        return CURRENT.get() == this ? "running" : state;
    }

    /** coroutine.resume(co, ...): {true, values...} or {false, error}. */
    public Object[] resume(Object[] args) {
        synchronized (this) {
            if (finished || closed) {
                return new Object[] {Boolean.FALSE, "cannot resume dead coroutine"};
            }
            if (!"suspended".equals(state)) {
                return new Object[] {Boolean.FALSE,
                        "cannot resume non-suspended coroutine"};
            }
            failed = false;
            failure = null;
            LuaCoroutine parent = CURRENT.get();
            if (parent != null) {
                parent.state = "normal";
            }
            state = "running";
            start();
        }
        Object[] values;
        try {
            inbox.put(args);
            values = outbox.take();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return new Object[] {Boolean.FALSE, "coroutine was interrupted"};
        } finally {
            LuaCoroutine me = CURRENT.get();
            if (me != null && "normal".equals(me.state)) {
                me.state = "running";
            }
        }
        if (failed) {
            return new Object[] {Boolean.FALSE, failure};
        }
        Object[] out = new Object[values.length + 1];
        out[0] = Boolean.TRUE;
        System.arraycopy(values, 0, out, 1, values.length);
        return out;
    }

    /** coroutine.yield(...) inside the body; returns the next resume args. */
    public Object[] yieldValues(Object[] values) {
        if (closed) {
            throw new CoroutineClosed();
        }
        state = "suspended";
        try {
            outbox.put(values);
            Object[] args = inbox.take();
            state = "running";
            if (closed) {
                throw new CoroutineClosed();
            }
            return args;
        } catch (InterruptedException e) {
            closed = true;
            throw new CoroutineClosed();
        }
    }

    /** coroutine.close(co): stop a suspended or dead coroutine. */
    public boolean close() {
        synchronized (this) {
            if ("running".equals(state) && CURRENT.get() != this) {
                return false;
            }
            closed = true;
            finished = true;
            state = "dead";
            if (thread != null) {
                thread.interrupt();
            }
        }
        return true;
    }

    private void start() {
        if (thread != null) {
            return;
        }
        thread = new Thread(new Runnable() {
            @Override
            public void run() {
                runBody();
            }
        }, "lua-coroutine");
        thread.setDaemon(true);
        thread.start();
    }

    private void runBody() {
        CURRENT.set(this);
        try {
            Object[] args = inbox.take();
            Object[] values;
            try {
                values = body.invoke(args);
            } catch (LuaError e) {
                fail(e.value);
                return;
            } catch (CoroutineClosed e) {
                finish();
                return;
            } catch (RuntimeException e) {
                fail(String.valueOf(e));
                return;
            } catch (StackOverflowError e) {
                fail("stack overflow");
                return;
            }
            finish();
            outbox.put(values);
        } catch (InterruptedException e) {
            finish();
        } finally {
            CURRENT.remove();
        }
    }

    private void fail(Object value) {
        failure = value;
        failed = true;
        finish();
        try {
            outbox.put(new Object[0]);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
    }

    private void finish() {
        finished = true;
        state = "dead";
    }

    /** Unwinds a closed coroutine; never visible to Lua code. */
    private static final class CoroutineClosed extends RuntimeException {
        private static final long serialVersionUID = 1L;

        CoroutineClosed() {
            super("coroutine closed", null, false, false);
        }
    }
}
'''


RUNTIME_FILES = {
    "LuaRuntime.java": _LUA_RUNTIME.replace("__PATTERN_ENGINE__", _PATTERN),
    "LuaCoroutine.java": _LUA_COROUTINE,
    "LuaTable.java": _LUA_TABLE,
    "LuaFunction.java": _LUA_FUNCTION,
    "Cell.java": _CELL,
    "LuaError.java": _LUA_ERROR,
}


def runtime_files(package: str = "") -> dict[str, str]:
    """Return the runtime Java sources, with an optional package declaration."""
    decl = f"package {package};\n\n" if package else ""
    return {name: text.replace("__PACKAGE_DECL__", decl) for name, text in RUNTIME_FILES.items()}
