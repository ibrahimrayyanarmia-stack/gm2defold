"""Lua code generator: GML ASTs (after scope.analyze and types.infer) -> Lua for the gm2defold runtime.

    from gml import load_project, analyze
    from gml.codegen import Generator

    gen = Generator(analyze(load_project("path/to/MyGame")))
    for unit in gen.project.units():
        print(gen.unit(unit))       # `function O.step(self) ... end`, script functions, ...

The output runs on LuaJIT and plain Lua 5.1 (no goto). Conventions of the generated code:

* `self` is the instance (or struct) and is written out: `hp -= 1` is `self.hp = self.hp - 1`. Script
  functions that use their caller's variables take it as their first parameter.
* In `with (obj) { ... }` the loop instance is `o` (`o2`, ... when nested) and GML's `other` is the
  surrounding `self`. `other` elsewhere is a collision event's parameter, or `gm.other`.
* A function stored in a variable is called without self, as in GML. If it uses self it is wrapped:
  `self.next = method(self, function(self) ... end)`.
* `objX.hp` reads the first instance (`first(objX).hp`) and `objX.hp = 1` writes all of them
  (`gm.set(objX, "hp", 1)`).
* Where GML's and Lua's rules differ and the types aren't known, a helper decides at run time:
  truthy(v), num(b), gm.add(a, b), gm.eq(a, b), ... (template/gm/ops.lua).

Control flow that Lua 5.1 lacks: every GML loop, switch, with and try being generated is a `_Scope` on
a stack. A jump that Lua can't make directly sets a flag, leaves the innermost construct, and is
issued again right after it (`_jump` and `_leave`).
"""
import re

from . import builtins as B
from . import scope as S
from . import types as T
from .ast import Node
from .project import DEFINITIONS

WIDTH = 110         # longest line before array and struct literals are split
INDENT = "\t"

# Lua operator precedences (higher binds tighter).
P_OR, P_AND, P_CMP, P_CONCAT, P_ADD, P_MUL, P_UNARY, P_ATOM, P_PREFIX = 1, 2, 3, 4, 5, 6, 7, 9, 10

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_BITOPS = {"&": "band", "|": "bor", "^": "bxor", "<<": "shl", ">>": "shr"}
_CMP = {"<", "<=", ">", ">="}

# Runtime functions with parameters that Lua tests as booleans: indices of those parameters.
BOOL_PARAMS = {
    "draw_rectangle": (4,), "draw_rectangle_colour": (8,), "draw_rectangle_color": (8,),
    "draw_roundrect": (4,), "draw_roundrect_ext": (6,), "draw_roundrect_colour": (6,),
    "draw_roundrect_color": (6,), "draw_roundrect_colour_ext": (8,), "draw_roundrect_color_ext": (8,),
    "draw_circle": (3,), "draw_circle_colour": (5,), "draw_circle_color": (5,),
    "draw_ellipse": (4,), "draw_ellipse_colour": (6,), "draw_ellipse_color": (6,),
    "draw_triangle": (6,), "draw_triangle_colour": (9,), "draw_triangle_color": (9,),
    "draw_healthbar": (9, 10), "gpu_set_fog": (0,), "audio_play_sound": (2,),
    "audio_play_sound_at": (7,), "audio_play_sound_on": (2,), "window_set_fullscreen": (0,),
    "instance_destroy": (1,), "instance_change": (1,), "instance_copy": (0,),
    "instance_deactivate_all": (0,), "instance_place_list": (4,),
    "collision_point": (3, 4), "collision_circle": (4, 5), "collision_line": (5, 6),
    "collision_rectangle": (5, 6), "collision_point_list": (3, 4), "collision_rectangle_list": (5, 6),
    "layer_set_visible": (1,), "layer_background_visible": (1,), "array_sort": (1,),
    "ds_list_sort": (1,), "move_wrap": (0, 1), "move_bounce_solid": (0,), "move_bounce_all": (0,),
}
# Runtime functions whose arguments must be numbers in Lua (booleans are converted).
NUM_PARAMS = T.RET_REAL | frozenset(
    "abs min max clamp sign round floor ceil power make_colour_rgb make_color_rgb".split())

_BOOL_BUILTINS = {"visible", "persistent", "solid"}
_NUM_BUILTINS = {n for n, m in T.BUILTIN_TYPES.items() if m == T.NUM}

# Name of the instance inside `with` (numbered if a local or an asset has it already).
_WITH_NAME = "o"


class CodegenError(Exception):
    pass


# --------------------------------------------------------------------------------------------
# Lua text

def lua_string(s):
    out = ['"']
    for ch in s:
        c = ord(ch)
        if ch == "\\" or ch == '"':
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif c < 32 or c == 127:
            out.append("\\%03d" % c)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def lua_number(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        if v != v:
            return "(0/0)"
        if v in (float("inf"), float("-inf")):
            return "math.huge" if v > 0 else "-math.huge"
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
    return repr(v)


def _comment(text):
    """`--` comment lines."""
    return ["-- " + line.rstrip() if line.strip() else "--" for line in text.splitlines()]


def _inline_comment(text):
    return "--[[%s]]" % text.replace("]]", "] ]").replace("\n", " ")


class Code:
    """A Lua expression and its precedence. P_PREFIX: may be indexed and called as it is."""
    __slots__ = ("s", "p")

    def __init__(self, s, p=P_ATOM):
        self.s, self.p = s, p

    def at(self, p):
        """The text, parenthesised unless it binds at least as tightly as `p`."""
        return self.s if self.p >= p else "(" + self.s + ")"

    def prefix(self):
        return self.at(P_PREFIX)


def _mask(e):
    """Possible value types of an expression."""
    return getattr(e, "t", T.ANY) & T.VALUES or T.ANY


def _pure(e):
    """No calls, assignments or object creation: may be evaluated twice, or not at all."""
    return all(n.kind not in ("Call", "New", "Prefix", "Postfix", "Function", "Array", "Struct", "Template")
               for n in e.walk())


def _simple(e):
    return e.kind in ("Ident", "Number", "String", "Literal") or (
        e.kind == "Member" and e.access in ("enum", "self", "global", "other")) or (
        e.kind == "Unary" and e.op == "-" and e.operand.kind == "Number")


_LOOPS = ("While", "DoUntil", "DoWhile", "For", "Repeat", "With")


def _jumps(body, kind, in_switch=False):
    """Does `body` contain a `kind` ("Break" / "Continue") that belongs to the construct around it?"""
    stack = [(s, in_switch) for s in body if s is not None]
    while stack:
        s, sw = stack.pop()
        k = s.kind
        if k == kind:
            if not (sw and kind == "Break"):
                return True
        elif k == "Block":
            stack.extend((x, sw) for x in s.body)
        elif k == "If":
            stack.extend((x, sw) for x in (s.then, s.else_) if x is not None)
        elif k == "Switch":
            stack.extend((x, True) for c in s.cases for x in c.body)
        elif k == "Try":
            stack.extend((x, sw) for x in (s.body, s.catch_body, s.finally_body) if x is not None)
    return False


def _assigned_names(nodes):
    """Names of the variables and fields assigned in the statements (not in nested functions)."""
    out = set()
    stack = [n for n in nodes if n is not None]
    while stack:
        n = stack.pop()
        k = n.kind
        if k in ("Function", "FunctionDecl"):
            continue
        if k in ("Assign", "Prefix", "Postfix", "Delete") and n.target.kind in ("Ident", "Member"):
            out.add(n.target.name)
        elif k == "VarDecl":
            out.add(n.name)
        elif k == "Try" and n.catch_var:
            out.add(n.catch_var)
        stack.extend(n.children())
    return out


# Runtime functions that can't run other game code or change an array.
_HARMLESS = T.RET_BOOL | T.RET_INT | T.RET_REAL | T.RET_STR | T.RET_ARGS | T.RET_OBJ_OR_NOONE
_HARMLESS_PREFIXES = ("draw_", "string", "is_", "gpu_", "show_debug_")


def _harmless(body):
    """Nothing in the statements can change a variable or the length of an array, except
    assignments in the statements themselves."""
    for n in body.walk():
        k = n.kind
        if k in ("New", "With", "FunctionDecl", "Function"):
            return False
        if k == "Call":
            c = n.callee
            if c.kind != "Ident" or c.sym.kind != S.RUNTIME or not (
                    c.name in _HARMLESS or c.name.startswith(_HARMLESS_PREFIXES)):
                return False
        elif k == "Assign" and n.target.kind == "Index":
            m = getattr(n.target.object, "t", T.ANY)
            if m & T.EMPTY or not m & T.MADE:
                return False        # may add elements
    return True


def _constant_fields(project):
    """Variables that are assigned once, in a Create event: no loop elsewhere can change them."""
    count, created = {}, set()
    for u in project.units():
        for n in u.program.walk():
            if n.kind in ("Assign", "Prefix", "Postfix", "Delete") and n.target.kind in ("Ident", "Member"):
                name = n.target.name
                count[name] = count.get(name, 0) + 1
                if u.event == "create" and n.kind == "Assign" and n.op == "=" and n.target.kind == "Ident" \
                        and n.target.sym.kind == S.SELF:
                    created.add(name)
            elif n.kind == "Call" and n.callee.kind == "Ident" and n.callee.name in (
                    "variable_instance_set", "variable_struct_set", "struct_set"):
                return set()
            elif n.kind == "Index" and n.accessor == "$" and n.object.kind == "Ident" \
                    and n.object.name in ("self", "other", "id"):
                return set()
    return {n for n in created if count[n] == 1}


class _Scope:
    """A construct that GML's break/continue/return may have to leave.

    kind    "loop" (a Lua loop), "once" (`repeat ... until true` around a loop body, so that Lua's
            break acts as continue), "switch" (the same around a switch), "with" and "try" (the body
            is a Lua function)
    flags   jump -> flag variable, for jumps that go on after this construct"""

    def __init__(self, kind):
        self.kind, self.flags = kind, {}


class _Func:
    """State of the Lua function being generated for one GML function (or event)."""

    def __init__(self, info, self_name, other_name):
        self.info = info
        self.self_name = self_name      # None: no self (see used_self)
        self.other_name = other_name    # None: gm.other
        self.used_self = False
        self.needs_current = False      # calls something that acts on gm.current / gm.other
        self.hoisted = set()            # locals declared at the top of the function
        self.reset(self_name)

    def reset(self, self_name):
        self.blocks = [set(self.info.locals[p] for p in self.info.params)]     # visible Lua locals
        self.scopes = []
        self.withs = [self_name]        # names of the nested selfs
        self.taken = set(self.info.locals.values())
        self.missing = set()            # used outside the Lua block that declares them
        self.used_static = False

    def fresh(self, base, globals_):
        name, n = base, 1
        while name in self.taken or name in globals_:
            n += 1
            name = base + str(n)
        self.taken.add(name)
        return name

    def visible(self, name):
        return any(name in b for b in self.blocks)


# --------------------------------------------------------------------------------------------

class Generator:
    def __init__(self, analysis):
        self.analysis = self.a = analysis
        self.project = analysis.project
        self.rt = analysis.runtime
        T.infer(analysis)
        self.constant_fields = _constant_fields(analysis.project)
        self.globals = set(self.project.assets) | {f.lua for f in analysis.functions.values()}
        self.todo = []          # (unit, line, message) of code that could not be translated
        self.f = None           # current _Func
        self.unit_ = None
        self.lines = []
        self.depth = 0
        self.statics = []       # file-level tables for the static variables of functions
        self.static_names = {}  # FunctionInfo -> table name

    # ----------------------------------------------------------------------------------------
    # Code units

    def unit(self, u):
        """Lua source of a code unit (no trailing newline)."""
        self.unit_, self.lines, self.depth, self.statics = u, [], 0, []
        if u.kind == "script":
            self.script(u)
        elif u.kind == "event":
            if u.event == DEFINITIONS or isinstance(u.event, str):
                head, end = "function O.%s(self)" % (u.event), "end"
            elif u.event:
                head, end = "O.collision[%s] = function(self, other)" % lua_string(u.event[1]), "end"
            else:
                head, end = "-- (unknown event %s)\nlocal function unknown_event(self)" % u.name, "end"
            other = "other" if isinstance(u.event, tuple) else None
            self.top_function(u, head, end, "self", other)
        elif u.kind == "instance":
            table = "C.definitions" if u.event == DEFINITIONS else "C"
            self.top_function(u, "%s[%s] = function(self)" % (table, lua_string(u.name)), "end", "self", None)
        else:
            self.top_function(u, "C[%s] = function()" % lua_string(u.name), "end", "self", None, own_self=True)
        return "\n".join(["local %s = {}" % s for s in self.statics] + self.lines)

    def top_function(self, u, head, end, self_name, other, own_self=False):
        body, f = self.function_body(u.info, u.program.body, self_name, other)
        self.emit(head)
        if own_self and f.used_self:
            self.lines.append(INDENT + "local self = {}")
        self.lines += body
        self.emit(end)

    def script(self, u):
        """Function declarations become global Lua functions; everything else runs once, when all
        scripts are loaded (GML runs it before the first room)."""
        rest = []
        for s in u.program.body:
            if s.kind == "FunctionDecl" and s.name:
                self.blank()
                self.script_function(s)
            else:
                rest.append(s)
        if any(s.kind not in ("Enum", "Macro", "GlobalVar") for s in rest):
            self.blank()
            body, _ = self.function_body(u.info, rest, "global", None)
            self.emit("gm.script_init(function()")
            self.lines += body
            self.emit("end)")
        elif rest and not self.lines:
            self.lines += self.function_body(u.info, rest, "global", None)[0]

    def blank(self):
        if self.lines:
            self.lines.append("")

    def script_function(self, s):
        info = s.info
        if s.constructor:
            self.emit("%s = %s" % (info.lua, self.constructor(s)))
            return
        body, f = self.function_body(info, s.body.body, "self", None, node=s)
        params = self.params(info)
        if info.needs_self:
            params = ["self"] + params
        elif f.used_self:       # should not happen; stay correct if it does
            body.insert(0, INDENT + "local self = gm.current")
        self.emit("function %s(%s)" % (info.lua, ", ".join(params)))
        self.lines += body
        self.emit("end")

    def params(self, info):
        return ["..."] if info.uses_arguments else [info.locals[p] for p in info.params]

    def function_body(self, info, stmts, self_name, other, node=None, prologue=()):
        """Lines of a function body, indented one level deeper than the current one. A local that
        is used outside the Lua block declaring it is found while generating; the body is then
        generated again with that local declared at the top."""
        outer = self.f, self.lines, self.depth
        f = _Func(info, self_name, other)
        n_todo = len(self.todo)
        try:
            self.f = f
            self.depth = outer[2] + 1
            while True:
                f.reset(self_name)
                self.lines = []
                del self.todo[n_todo:]
                f.blocks[0] |= f.hoisted
                if info.uses_arguments:
                    if info.params:
                        self.emit("local %s = ..." % ", ".join(info.locals[p] for p in info.params))
                    self.emit("local argument, argument_count = arr(...), select(\"#\", ...)")
                if f.hoisted:
                    self.emit("local " + ", ".join(sorted(f.hoisted)))
                for p in (node.params if node is not None else ()):
                    if p.default is not None and not (p.default.kind == "Literal" and p.default.value is None):
                        name = info.locals[p.name]
                        self.emit("if %s == nil then %s = %s end" % (name, name, self.expr(p.default).s))
                for p in prologue:
                    p()
                self.stmts(stmts, new_block=False)
                if not f.missing:
                    break
                f.hoisted |= f.missing
            return self.lines, f
        finally:
            self.f, self.lines, self.depth = outer

    # ----------------------------------------------------------------------------------------
    # Emitting

    def emit(self, text):
        self.lines.append(INDENT * self.depth + text)

    def note(self, node, message):
        self.todo.append((self.unit_, node.line, message))

    def fresh(self, base):
        return self.f.fresh(base, self.globals)

    def block(self, stmts):
        """An indented Lua block. Returns True if its end can't be reached."""
        self.depth += 1
        try:
            return self.stmts(stmts)
        finally:
            self.depth -= 1

    def stmts(self, stmts, new_block=True):
        """Statements in a Lua block. Lua only allows return and break at the end of a block, so
        whatever follows them (it can't run) is dropped."""
        if new_block:
            self.f.blocks.append(set())
        try:
            for s in stmts:
                if s is not None and self.stmt(s):
                    return True
            return False
        finally:
            if new_block:
                self.f.blocks.pop()

    def capture(self, fn):
        """Run `fn` and return the lines it emitted (and its result)."""
        saved, self.lines = self.lines, []
        try:
            r = fn()
            return self.lines, r
        finally:
            self.lines = saved

    # ----------------------------------------------------------------------------------------
    # Statements. A handler returns True if the statement ends the Lua block.

    def stmt(self, s):
        handler = getattr(self, "s_" + s.kind, None)
        if handler is None:
            raise CodegenError("no code generator for statement " + s.kind)
        return handler(s)

    def s_Block(self, s):
        # GML blocks don't scope variables, so the statements go straight into the current block
        for x in s.body:
            if self.stmt(x):
                return True
        return False

    @staticmethod
    def body(s):
        if s is None:
            return []
        return s.body if s.kind == "Block" else [s]

    def s_Unparsed(self, s):
        self.note(s, "unparsed: " + s.message)
        self.emit("-- TODO(gm2defold): unparsed (%s)" % s.message)
        for line in _comment(s.source):
            self.emit(line)

    def s_GlobalVar(self, s):
        self.emit("-- globalvar " + ", ".join(s.names))

    def s_Enum(self, s):
        values = self.a.enums.get(s.name, {})
        self.emit("-- enum %s: %s" % (s.name, ", ".join(
            "%s = %s" % (m.name, values.get(m.name)) for m in s.members)))

    def s_Macro(self, s):
        self.emit("-- #macro %s %s" % (s.name, s.source.replace("\n", " ")))

    # -- locals --
    def declare(self, name, value):
        """`local name = value`, or a plain assignment if the local is already visible. `value` is
        a string or None."""
        f = self.f
        if f.visible(name):
            if value is not None:
                self.emit("%s = %s" % (name, value))
            return
        self.emit("local %s = %s" % (name, value) if value is not None else "local " + name)
        f.blocks[-1].add(name)

    def s_Var(self, s):
        plain = []
        for d in s.decls:
            if d.value is None:
                # without a value the variable keeps its old one in the next turn of a loop
                if self.in_loop() and d.lua not in self.f.hoisted and not self.f.visible(d.lua):
                    self.f.missing.add(d.lua)
                if not self.f.visible(d.lua):
                    plain.append(d.lua)
                    self.f.blocks[-1].add(d.lua)
                continue
            if plain:
                self.emit("local " + ", ".join(plain))
                plain = []
            self.assign_value(d.value, lambda v, d=d: self.declare(d.lua, v),
                              lambda d=d: self.declare(d.lua, None))
        if plain:
            self.emit("local " + ", ".join(plain))

    def in_loop(self):
        return any(c.kind != "try" for c in self.f.scopes)

    def assign_value(self, value, write, prepare=None):
        """Store the value of an expression with `write(lua)`. `c ? a : b` becomes an if statement
        when Lua's `c and a or b` would be wrong."""
        if value.kind == "Ternary" and not self.ternary_inline(value):
            if prepare:
                prepare()
            self.emit("if %s then" % self.cond(value.cond).s)
            for branch, last in ((value.then, False), (value.else_, True)):
                self.depth += 1
                self.f.blocks.append(set())
                self.assign_value(branch, write)
                self.f.blocks.pop()
                self.depth -= 1
                self.emit("end" if last else "else")
            return
        write(self.expr(value).s)

    def s_Static(self, s):
        info = self.f.info
        if info.kind == "constructor":
            return      # collected by constructor()
        table = self.static_table(info)
        for d in s.decls:
            if d.value is not None:
                name = self.field(table, d.name)
                self.emit("if %s == nil then %s = %s end" % (name, name, self.expr(d.value).s))

    def static_table(self, info):
        name = self.static_names.get(info)
        if name is None:
            base = "static_" + re.sub(r"\W", "_", info.name or "fn")
            name, n = base, 1
            while name in self.static_names.values():
                n += 1
                name = "%s%d" % (base, n)
            self.static_names[info] = name
        if name not in self.statics:
            self.statics.append(name)
        return name

    # -- assignment --
    def s_Assign(self, s):
        self.assign(s.target, s.op, s.value)

    def assign(self, target, op, value):
        if op == "??=":
            current = self.expr(target).at(P_CMP + 1)
            self.emit("if %s == nil then" % current)
            self.depth += 1
            self.assign(target, "=", value)
            self.depth -= 1
            self.emit("end")
            return
        if op != "=" and not _pure(target):
            target = self.stable(target)
        write = self.writer(target)
        if op == "=":
            self.assign_value(value, lambda v: write(self.coerce_store(target, value, v)))
        else:
            write(self.binary(op[:-1], self.expr(target), _mask(target), self.expr(value), _mask(value)).s)

    def stable(self, target):
        """Evaluate the parts of a target with side effects once: the parts become locals."""
        def temp(e):
            if _pure(e):
                return e
            name = self.fresh("_t")
            self.emit("local %s = %s" % (name, self.expr(e).s))
            n = Node("Ident", e.line, e.col, name=name)
            n.sym = S.Symbol(S.LOCAL, name, name)
            n.t = getattr(e, "t", T.ANY)
            self.f.blocks[-1].add(name)
            return n
        if target.kind == "Member":
            out = Node("Member", target.line, target.col, object=temp(target.object), name=target.name)
            out.access = target.access
        elif target.kind == "Index":
            out = Node("Index", target.line, target.col, object=temp(target.object),
                       accessor=target.accessor, indices=[temp(i) for i in target.indices])
        else:
            return target
        out.t = getattr(target, "t", T.ANY)
        return out

    def coerce_store(self, target, value, lua):
        """Built-in instance variables that the runtime uses as booleans or numbers."""
        name = target.name if target.kind in ("Ident", "Member") else None
        if name is None or (target.kind == "Ident" and target.sym.kind != S.BUILTIN) or (
                target.kind == "Member" and target.access in ("enum", "global")):
            return lua
        m = _mask(value)
        if name in _BOOL_BUILTINS and m != T.BOOL:
            if value.kind == "Number":
                return "true" if value.value > 0.5 else "false"
            return "truthy(%s)" % lua
        if name in _NUM_BUILTINS and m == T.BOOL:
            return "num(%s)" % lua
        return lua

    def writer(self, t):
        """A function that emits the assignment of a Lua expression to the target."""
        k = t.kind
        if k == "Ident":
            sym = t.sym
            if sym.kind == S.BUILTIN_GLOBAL and t.name == "room":
                return lambda v: self.emit("room_goto(%s)" % v)
            if sym.kind == S.STATIC and self.f.info.kind == "constructor":
                return lambda v: self.emit("gm.set_static(%s, %s, %s)" % (self.self_(), lua_string(t.name), v))
            name = self.expr(t).s
            return lambda v: self.emit("%s = %s" % (name, v))
        if k == "Member":
            if t.access == "object":
                obj = self.expr(t.object).s
                return lambda v: self.emit("gm.set(%s, %s, %s)" % (obj, lua_string(t.name), v))
            name = self.expr(t).s
            return lambda v: self.emit("%s = %s" % (name, v))
        if k == "Index":
            return self.index_writer(t)
        self.note(t, "can't assign to this expression")
        code = self.expr(t).s
        return lambda v: self.emit("-- TODO(gm2defold): cannot assign to %s" % code.split("\n")[0])

    @staticmethod
    def made_by_assignment(e):
        """`e` is an element (of a plain variable) that only becomes an array when it is assigned to."""
        if e.kind != "Index" or e.accessor is not None or len(e.indices) != 1 or not _pure(e) \
                or e.object.kind not in ("Ident", "Member"):
            return False
        if e.object.kind == "Member" and e.object.access == "object":
            return False
        m = getattr(e, "t", T.ANY)
        return bool(m & T.ARR) and not m & T.MADE and not m & T.VALUES & ~(T.ARR | T.NIL)

    def index_writer(self, t):
        base = t.object
        if t.accessor is None:
            m = getattr(base, "t", T.ANY)
            grows = m & T.EMPTY or not m & (T.MADE | T.OBJ)
            idx = [self.index(i) for i in t.indices]
            if len(idx) == 1 and self.made_by_assignment(base):
                # c[1][2] = v where neither c nor c[1] was created
                outer = base.object
                name = self.expr(outer).s
                first = self.index(base.indices[0])
                if not getattr(outer, "t", T.ANY) & T.MADE:
                    self.emit("if %s == nil then %s = {} end" % (name, name))
                return lambda v: self.emit("gm.array_set2(%s, %s, %s, %s)" % (name, first, idx[0], v))
            if base.kind == "Member" and base.access == "object" and len(idx) == 1:
                obj = self.expr(base.object).s
                return lambda v: self.emit("gm.set_index(%s, %s, %s, %s)" % (
                    obj, lua_string(base.name), idx[0], v))
            if len(idx) == 1 and m & T.MADE and t.indices[0].kind == "Number" and t.indices[0].value > 0 \
                    and not m & T.VALUES & ~(T.ARR | T.NIL):
                # may skip elements of an array literal: only array_set fills the gap
                name = self.expr(base).s
                return lambda v: self.emit("array_set(%s, %s, %s)" % (name, idx[0], v))
            if grows and m & T.ARR and m & T.VALUES & ~(T.ARR | T.NIL) == 0:
                # arrays that grow by assignment: gaps are filled with 0, as in GML
                name = self.expr(base).s
                if not m & T.MADE and _pure(base):
                    self.emit("if %s == nil then %s = {} end" % (name, name))
                return lambda v: self.emit("array_set(%s, %s, %s)" % (name, ", ".join(idx[:1]), v)
                                           if len(idx) == 1 else
                                           "gm.array_set2(%s, %s, %s)" % (name, ", ".join(idx), v))
            if len(idx) > 1 and not m & T.MADE:
                name = self.expr(base).s
                if _pure(base):
                    self.emit("if %s == nil then %s = {} end" % (name, name))
                return lambda v: self.emit("gm.array_set2(%s, %s, %s)" % (name, ", ".join(idx), v))
        if t.accessor == "|":
            args = ", ".join([self.expr(base).s] + [self.index(i) for i in t.indices])
            return lambda v: self.emit("array_set(%s, %s)" % (args, v))
        name = self.expr(t).s
        return lambda v: self.emit("%s = %s" % (name, v))

    def s_Delete(self, s):
        self.writer(s.target)("nil")

    def s_ExprStmt(self, s):
        e = s.expr
        if e.kind in ("Prefix", "Postfix"):
            one = Node("Number", e.line, e.col, value=1, raw="1")
            one.t = T.INT
            self.assign(e.target, "+=" if e.op == "++" else "-=", one)
            return
        code = self.expr(e).s
        if e.kind in ("Call", "New") and code.endswith(")") and not code.startswith("("):
            self.emit(code)
        elif not _pure(e):
            self.emit("do local _ = %s end" % code)
        else:
            self.emit("-- (no effect) " + code.split("\n")[0])

    # -- if --
    def s_If(self, s):
        word = "if"
        ends = True
        while True:
            cond = self.cond(s.cond).s
            self.emit("%s %s then" % (word, cond))
            ends = self.block(self.body(s.then)) and ends
            if s.else_ is None:
                ends = False
                break
            if s.else_.kind == "If":
                s, word = s.else_, "elseif"
                continue
            self.emit("else")
            ends = self.block(self.body(s.else_)) and ends
            break
        self.emit("end")
        return ends

    # -- jumps --
    def s_Break(self, s):
        if not self.f.scopes:
            return False
        return self.jump("break")

    def s_Continue(self, s):
        if not self.f.scopes:
            return False
        return self.jump("continue")

    def s_Exit(self, s):
        return self.jump("return")

    def s_Return(self, s):
        if s.value is None:
            return self.jump("return")
        if not self.f.scopes or not any(c.kind in ("with", "try") for c in self.f.scopes):
            v = s.value
            if v.kind == "Ternary" and not self.ternary_inline(v):
                self.emit("if %s then" % self.cond(v.cond).s)
                for branch, last in ((v.then, False), (v.else_, True)):
                    self.depth += 1
                    self.return_value(branch)
                    self.depth -= 1
                    self.emit("end" if last else "else")
                return True
            self.emit("return " + self.expr(v).s)
            return True
        return self.jump("return", self.expr(s.value).s)

    def return_value(self, value):
        self.s_Return(Node("Return", value.line, value.col, value=value))

    def jump(self, kind, value=None):
        """Emit a break / continue / return. Returns True (the Lua block ends)."""
        scopes = self.f.scopes
        if kind == "return":
            i = len(scopes) - 1
            while i >= 0 and scopes[i].kind not in ("with", "try"):
                i -= 1
            if i < 0:
                self.emit("return" + (" " + value if value is not None else ""))
                return True
            c = scopes[i]
            self.set_flag(c, kind, value)
            self.emit("return false" if c.kind == "with" else "return")
            return True
        c = scopes[-1]
        if c.kind == "with":
            self.emit("return false" if kind == "break" else "return")
        elif c.kind == "try":
            self.set_flag(c, kind)
            self.emit("return")
        elif c.kind == "loop":
            self.emit("break")      # `continue` here only happens in a loop with a "once" inside
        elif (c.kind == "once") == (kind == "continue"):
            self.emit("break")
        else:
            self.set_flag(c, kind)
            self.emit("break")
        return True

    def set_flag(self, c, kind, value=None):
        flag = c.flags.get(kind)
        if flag is None:
            flag = c.flags[kind] = self.fresh({"break": "_break", "continue": "_continue", "return": "_return"}[kind])
        if value is None:
            self.emit("%s = true" % flag)
        else:
            if "value" not in c.flags:
                c.flags["value"] = self.fresh("_value")
            self.emit("%s, %s = true, %s" % (flag, c.flags["value"], value))

    def construct(self, kind, emit_body, after=None):
        """Generate a construct and the jumps that go on after it. `emit_body` emits it with the
        _Scope pushed. `after` emits code that must run before the jumps go on (finally)."""
        c = _Scope(kind)
        self.f.scopes.append(c)
        lines, _ = self.capture(emit_body)
        self.f.scopes.pop()
        flags = list(c.flags.values())
        if flags:
            self.emit("local " + ", ".join(flags))
        self.lines += lines
        if after:
            after()
        for k in ("break", "continue", "return"):
            if k in c.flags:
                self.emit("if %s then" % c.flags[k])
                self.depth += 1
                self.jump(k, c.flags.get("value") if k == "return" else None)
                self.depth -= 1
                self.emit("end")

    # -- loops --
    def loop_body(self, stmts, step=None):
        """The body of a Lua loop, one level deeper; `step` is a statement that `continue` must
        not skip. Returns True if the end of the body can't be reached."""
        self.depth += 1
        self.f.blocks.append(set())
        ends = False
        if _jumps(stmts, "Continue"):
            def once():
                self.emit("repeat")
                self.block(stmts)
                self.emit("until true")
            self.construct("once", once)
        else:
            ends = self.stmts(stmts, new_block=False)
        if step is not None and not ends:
            self.stmt(step)
        self.f.blocks.pop()
        self.depth -= 1
        return ends

    def s_While(self, s):
        def emit():
            self.emit("while %s do" % self.cond(s.cond).s)
            self.loop_body(self.body(s.body))
            self.emit("end")
        self.construct("loop", emit)

    def s_DoUntil(self, s, until=True):
        def emit():
            self.emit("repeat")
            self.f.blocks.append(set())     # the condition sees the body's locals
            self.depth += 1
            stmts = self.body(s.body)
            if _jumps(stmts, "Continue"):
                def once():
                    self.emit("repeat")
                    self.block(stmts)
                    self.emit("until true")
                self.construct("once", once)
            else:
                self.stmts(stmts, new_block=False)
            self.depth -= 1
            c = self.cond(s.cond)
            self.emit("until " + (c.s if until else "not " + c.at(P_UNARY)))
            self.f.blocks.pop()
        self.construct("loop", emit)

    def s_DoWhile(self, s):
        self.s_DoUntil(s, until=False)

    def s_Repeat(self, s):
        def emit():
            m = _mask(s.count)
            n = self.expr(s.count).s
            if m & T.VALUES & ~T.INT:
                n = "math.floor(%s)" % self.numeric(s.count).s
            self.emit("for _ = 1, %s do" % n)
            self.loop_body(self.body(s.body))
            self.emit("end")
        self.construct("loop", emit)

    def s_For(self, s):
        numeric = self.numeric_for(s)
        if numeric:
            var, start, limit, step = numeric

            def emit():
                self.emit("for %s = %s, %s%s do" % (var, start, limit, "" if step == 1 else ", %d" % step))
                self.f.blocks.append({var})
                self.loop_body(self.body(s.body))
                self.f.blocks.pop()
                self.emit("end")
            self.construct("loop", emit)
            return
        own_block = s.init is not None and s.init.kind == "Var" and any(
            not self.f.visible(d.lua) for d in s.init.decls)
        if own_block:
            self.emit("do")
            self.depth += 1
            self.f.blocks.append(set())
        if s.init is not None:
            self.stmt(s.init)

        def emit():
            self.emit("while %s do" % (self.cond(s.cond).s if s.cond is not None else "true"))
            self.loop_body(self.body(s.body), s.step)
            self.emit("end")
        self.construct("loop", emit)
        if own_block:
            self.f.blocks.pop()
            self.depth -= 1
            self.emit("end")

    def numeric_for(self, s):
        """(variable, start, limit, step) if the loop can be a Lua numeric `for`: it counts a
        whole-number local up or down by a constant, and the body changes neither the counter nor
        the limit."""
        if s.init is None or s.init.kind != "Var" or len(s.init.decls) != 1 or s.cond is None or s.step is None:
            return None
        d = s.init.decls[0]
        if d.value is None or _mask(d.value) != T.INT or self.f.visible(d.lua):
            return None
        step = s.step.expr if s.step.kind == "ExprStmt" else s.step
        if step.kind in ("Prefix", "Postfix") and step.target.kind == "Ident" and step.target.name == d.name:
            by = 1 if step.op == "++" else -1
        elif step.kind == "Assign" and step.op in ("+=", "-=") and step.target.kind == "Ident" \
                and step.target.name == d.name and step.value.kind == "Number" \
                and isinstance(step.value.value, int) and step.value.value > 0:
            by = step.value.value if step.op == "+=" else -step.value.value
        else:
            return None
        c = s.cond
        if c.kind != "Binary" or c.left.kind != "Ident" or c.left.name != d.name:
            return None
        if c.op not in (("<", "<=") if by > 0 else (">", ">=")):
            return None
        limit = c.right
        assigned = _assigned_names([s.body])
        if d.name in assigned or _mask(limit) & ~T.NUM or not self.constant_limit(limit, s.body, assigned | {d.name}):
            return None
        lua = self.expr(limit)
        if c.op == "<":
            if limit.kind == "Number":
                v = limit.value
                lua = lua_number(int(v) - 1 if float(v).is_integer() else int(v // 1))
            elif _mask(limit) == T.INT:
                lua = lua.at(P_ADD) + " - 1"
            else:
                lua = "math.ceil(%s) - 1" % lua.s
        elif c.op == ">":
            if limit.kind == "Number":
                v = limit.value
                lua = lua_number(int(v // 1) + 1)
            elif _mask(limit) == T.INT:
                lua = lua.at(P_ADD) + " + 1"
            else:
                lua = "math.floor(%s) + 1" % lua.s
        else:
            lua = lua.s
        return d.lua, self.expr(d.value).s, lua, by

    def constant_limit(self, e, body, assigned):
        """The value of `e` can't change while `body` runs."""
        harmless = None
        for n in e.walk():
            k = n.kind
            if k in ("Number", "Binary", "Unary") or (k == "Member" and n.access == "enum"):
                continue
            if k == "Ident":
                sk = n.sym.kind
                if n.name in assigned:
                    return False
                if sk in (S.LOCAL, S.ENUM, S.RUNTIME) or (sk == S.SELF and n.name in self.constant_fields):
                    continue
                if sk not in (S.SELF, S.GLOBAL, S.KEYWORD, S.ASSET):
                    return False
            elif k == "Member":
                if n.name in assigned:
                    return False
            elif k == "Call":
                if n.callee.kind != "Ident" or n.callee.sym.kind != S.RUNTIME or n.callee.name != "array_length":
                    return False
            elif k != "Index":
                return False
            if harmless is None:
                harmless = _harmless(body)
            if not harmless:
                return False
        return True

    # -- with --
    def s_With(self, s):
        f = self.f
        target = self.expr(s.target).s
        name = self.fresh(_WITH_NAME)

        def emit():
            self.emit("with_(%s, function(%s)" % (target, name))
            f.withs.append(name)
            self.block(self.body(s.body))
            f.withs.pop()
            self.emit("end)")
        self.construct("with", emit)
        f.taken.discard(name)

    # -- switch --
    def s_Switch(self, s):
        if not s.cases:
            return self.s_ExprStmt(s)
        value = s.expr
        if not _simple(value):
            name = self.fresh("_switch")
            self.emit("local %s = %s" % (name, self.expr(value).s))
            self.f.blocks[-1].add(name)
            code = Code(name, P_PREFIX)
        else:
            code = self.expr(value)

        def test(c):
            return self.equal(code, value, self.expr(c.test), c.test)

        # group `case 1: case 2: body`
        groups = []
        for c in s.cases:
            if groups and not groups[-1][1]:
                groups[-1][0].append(c)
                groups[-1][1] = c.body
            else:
                groups.append([[c], c.body])

        def tests(cases):
            out = [test(c) for c in cases if c.test is not None]
            if len(out) == 1:
                return out[0]
            return Code(" or ".join(t.at(P_OR) for t in out), P_OR)

        if self.switch_is_chain(groups):
            default = next((g for g in groups if any(c.test is None for c in g[0])), None)
            rest = [g for g in groups if g is not default]
            ends = default is not None
            word = "if"
            for cases, body in rest:
                self.emit("%s %s then" % (word, tests(cases).s))
                ends = self.block(self.strip_break(body)) and not self.ends_in_break(body) and ends
                word = "elseif"
            if default is not None:
                if rest:
                    if self.strip_break(default[1]):
                        self.emit("else")
                        ends = self.block(self.strip_break(default[1])) and not self.ends_in_break(default[1]) and ends
                    else:
                        ends = False
                else:
                    self.emit("do")
                    ends = self.block(self.strip_break(default[1])) and not self.ends_in_break(default[1])
            self.emit("end")
            return ends

        # fall-through: find the group to start at, then run the groups from there on
        case = self.fresh("_case")
        start = str(len(groups) + 1)
        for i, (cases, _) in enumerate(groups):
            if any(c.test is None for c in cases):
                start = str(i + 1)
        self.emit("local " + case)
        self.f.blocks[-1].add(case)
        word = "if"
        for i, (cases, _) in enumerate(groups):
            if any(c.test is not None for c in cases):
                self.emit("%s %s then %s = %d" % (word, tests(cases).s, case, i + 1))
                word = "elseif"
        if word == "if":
            self.emit("%s = %s" % (case, start))
        else:
            self.emit("else %s = %s end" % (case, start))

        def emit():
            self.emit("repeat")
            self.depth += 1
            for i, (cases, body) in enumerate(groups):
                self.emit("if %s <= %d then" % (case, i + 1))
                self.block(body)
                self.emit("end")
            self.depth -= 1
            self.emit("until true")
        self.construct("switch", emit)
        return False

    @staticmethod
    def flat(body):
        while len(body) == 1 and body[0].kind == "Block":
            body = body[0].body
        return body

    def ends_in_break(self, body):
        body = self.flat(body)
        return bool(body) and body[-1].kind == "Break"

    def strip_break(self, body):
        body = self.flat(body)
        return body[:-1] if body and body[-1].kind == "Break" else body

    def switch_is_chain(self, groups):
        """Every case leaves the switch at its end and nowhere else, so if/elseif will do."""
        for i, (_, body) in enumerate(groups):
            body = self.flat(body)
            if _jumps(self.strip_break(body), "Break"):
                return False
            if i + 1 < len(groups) and not self.leaves(body):
                return False
        return True

    def leaves(self, body):
        if not body:
            return False
        s = body[-1]
        if s.kind in ("Break", "Exit", "Return", "Continue", "Throw"):
            return True
        if s.kind == "Block":
            return self.leaves(s.body)
        if s.kind == "If":
            return s.else_ is not None and self.leaves(self.body(s.then)) and self.leaves(self.body(s.else_)) \
                and not _jumps([s], "Break")
        return False

    # -- exceptions --
    def s_Throw(self, s):
        self.emit("gm.throw(%s)" % self.expr(s.value).s)

    def s_Try(self, s):
        ok, err = self.fresh("_ok"), self.fresh("_err")
        self.emit("local %s, %s" % (ok, err))
        self.f.blocks[-1] |= {ok, err}

        def attempt(body, catch_var=None):
            self.emit("%s, %s = gm.try(function()" % (ok, err))
            self.f.blocks.append(set())
            self.depth += 1
            if catch_var:
                self.declare(catch_var, err)
            self.stmts(body, new_block=False)
            self.depth -= 1
            self.f.blocks.pop()
            self.emit("end)")

        def catch():
            if s.catch_body is None:
                return
            self.emit("if not %s then" % ok)
            self.f.blocks.append(set())
            self.depth += 1
            if s.finally_body is None:
                if s.catch_var:
                    self.declare(s.catch_lua, err)
                self.stmts(s.catch_body.body, new_block=False)
            else:
                attempt(s.catch_body.body, s.catch_lua if s.catch_var else None)
            self.depth -= 1
            self.f.blocks.pop()
            self.emit("end")

        if s.finally_body is None:
            self.construct("try", lambda: attempt(s.body.body))
            catch()
            return

        def both():
            attempt(s.body.body)
            catch()

        def finish():
            self.emit("do")
            self.block(s.finally_body.body)
            self.emit("end")
            self.emit("if not %s then gm.rethrow(%s) end" % (ok, err))
        self.construct("try", both, after=finish)

    # -- functions --
    def s_FunctionDecl(self, s):
        """`function foo() {}` inside an event or function: a method variable of self."""
        if s.name is None:
            return
        name = self.field(self.self_(), s.name)
        self.emit("%s = %s" % (name, self.constructor(s) if s.constructor else self.function_value(s)))

    # ----------------------------------------------------------------------------------------
    # Functions as values

    def function_value(self, node, bind=None):
        """Lua for a function expression. bind: Lua expression of the self to bind (default: the
        current self); "" leaves it unbound, taking self as its first parameter."""
        info = node.info
        body, f = self.function_body(info, node.body.body, "self", None, node=node)
        params = self.params(info)
        needs = f.used_self or f.needs_current
        end = INDENT * self.depth + "end"
        if not needs and bind != "":
            if not body:
                return "function(%s) end" % ", ".join(params)
            return "\n".join(["function(%s)" % ", ".join(params)] + body + [end])
        head = "function(%s)" % ", ".join(["self"] + params)
        text = "\n".join([head] + body + [end])
        if bind == "":
            return text
        return "method(%s, %s)" % (bind or self.self_(), text)

    def constructor(self, node):
        """gm.constructor(name, function(self, ...) ... end[, parent[, statics]])"""
        info = node.info

        def call_parent():
            p = node.parent
            args = "".join(", " + self.expr(a).s for a in p.args)
            self.emit("gm.construct(%s, self%s)" % (self.expr(p.callee).s, args))

        body, f = self.function_body(info, node.body.body, "self", None, node=node,
                                     prologue=[call_parent] if node.parent is not None else [])
        end = INDENT * self.depth + "end"
        args = [lua_string(node.name or ""),
                "\n".join(["function(%s)" % ", ".join(["self"] + self.params(info))] + body + [end])]
        statics = [d for n in self.own_statements(node.body) if n.kind == "Static" for d in n.decls]
        if node.parent is not None or statics:
            callee = node.parent.callee if node.parent is not None else None
            if callee is None:
                args.append("nil")
            elif callee.kind == "Ident" and callee.sym.kind == S.FUNCTION:
                args.append(lua_string(callee.sym.lua))     # by name: it may be loaded later
            else:
                args.append(self.expr(callee).s)
        if statics:
            def define():
                for d in statics:
                    if d.value is None:
                        continue
                    if d.value.kind == "Function":
                        value = "gm.unbound(%s)" % self.function_value(d.value, bind="")
                    else:
                        value = self.expr(d.value).s
                    self.emit("%s = %s" % (self.field("static", d.name), value))
            lines, sf = self.function_body(info, [], "self", None, prologue=[define])
            args.append("\n".join(["function(%s)" % ", ".join(["self", "static"] + self.params(info))]
                                  + lines + [end]))
        return "gm.constructor(%s)" % ", ".join(args)

    @staticmethod
    def own_statements(body):
        """All statements of a function body except those of nested functions."""
        stack = [body]
        while stack:
            n = stack.pop()
            if n.kind in ("Function", "FunctionDecl"):
                continue
            yield n
            stack.extend(reversed(list(n.children())))

    # ----------------------------------------------------------------------------------------
    # self and other

    def self_(self):
        f = self.f
        name = f.withs[-1]
        if len(f.withs) == 1:
            f.used_self = f.used_self or name == "self"
        return name

    def other(self):
        f = self.f
        if len(f.withs) > 1:
            name = f.withs[-2]
            if len(f.withs) == 2 and name == "self":
                f.used_self = True
            return name
        if f.other_name:
            return f.other_name
        f.needs_current = True
        return "gm.other"

    @staticmethod
    def field(base, name):
        if _NAME.match(name) and name not in B.LUA_KEYWORDS:
            return "%s.%s" % (base, name)
        return "%s[%s]" % (base, lua_string(name))

    # ----------------------------------------------------------------------------------------
    # Expressions

    def expr(self, e):
        return getattr(self, "e_" + e.kind)(e)

    def cond(self, e):
        """An expression as a Lua condition (GML: numbers above 0.5 are true)."""
        k = e.kind
        if k == "Literal":
            return Code("true" if e.value else "false")
        if k == "Number":
            return Code("true" if e.value > 0.5 else "false")
        if k == "Unary" and e.op == "!":
            return Code("not " + self.cond(e.operand).at(P_UNARY), P_UNARY)
        if k == "Binary" and e.op in ("&&", "||"):
            return self.logic(e)
        code = self.expr(e)
        if _mask(e) & ~(T.BOOL | T.NIL) == 0:
            return code
        return Code("truthy(%s)" % code.s, P_PREFIX)

    def logic(self, e):
        spine, op = [], e.op
        while e.kind == "Binary" and e.op == op:
            spine.append(e.right)
            e = e.left
        p, word = (P_AND, " and ") if op == "&&" else (P_OR, " or ")
        parts = [self.cond(x) for x in [e] + spine[::-1]]
        return Code(word.join(c.at(p) for c in parts), p)

    def number(self, code, mask):
        """Make sure a boolean becomes 0 or 1. An unknown value is left alone: the runtime gives
        booleans arithmetic of their own (gm/ops.lua), but Lua can't compare them."""
        if mask & T.BOOL and mask != T.ANY:
            return Code("num(%s)" % code.s, P_PREFIX)
        return code

    def numeric(self, e):
        return self.number(self.expr(e), _mask(e))

    def index(self, e):
        """An array index: GML drops the fraction."""
        m = _mask(e)
        code = self.numeric(e)
        if m & T.REAL and not m & (T.STR | T.OBJ | T.ARR):
            return "math.floor(%s)" % code.s
        return code.s

    # -- literals --
    def e_Number(self, e):
        return Code(lua_number(e.value))

    def e_String(self, e):
        return Code(lua_string(e.value))

    def e_Literal(self, e):
        return Code("nil" if e.value is None else "true" if e.value else "false")

    def e_Template(self, e):
        parts = []
        for p in e.parts:
            if p.kind == "String":
                if p.value:
                    parts.append(lua_string(p.value))
            elif _mask(p) == T.STR:
                parts.append(self.expr(p).at(P_CONCAT + 1))
            else:
                parts.append("str(%s)" % self.expr(p).s)
        if not parts:
            return Code('""')
        if len(parts) == 1:
            return Code(parts[0], P_PREFIX if parts[0].endswith(")") else P_CONCAT)
        return Code(" .. ".join(parts), P_CONCAT)

    def items(self, open_, items, close):
        """`open_ a, b close` on one line, or one item per line if that gets too long."""
        one = open_ + ", ".join(items) + close
        if not items or ("\n" not in one and len(one) + len(INDENT * self.depth) * 4 <= WIDTH):
            return one
        pad = INDENT * (self.depth + 1)
        if all("\n" not in i and len(i) <= 24 for i in items):      # fill lines with short items
            lines, line = [], ""
            for i in items:
                if line and len(line) + len(i) > WIDTH - 20:
                    lines.append(line)
                    line = ""
                line += (" " if line else "") + i + ","
            lines.append(line)
        else:
            lines = [i + "," for i in items]
        lines[-1] = lines[-1][:-1]
        return "%s\n%s\n%s%s" % (open_.rstrip(), "\n".join(pad + l for l in lines), INDENT * self.depth, close.lstrip())

    def deeper(self, fn):
        self.depth += 1
        try:
            return fn()
        finally:
            self.depth -= 1

    def e_Array(self, e):
        if not e.items:
            return Code("{}")
        items = self.deeper(lambda: [self.expr(i).s for i in e.items])
        if len(items) <= 50:
            return Code(self.items("arr(", items, ")"), P_PREFIX)
        # too many for a call: a table constructor has no limit
        if e.items[-1].kind == "Call":
            items[-1] = "(%s)" % items[-1]
        items[0] = "[0] = " + items[0]
        return Code(self.items("{", items, "}"))

    def e_Struct(self, e):
        if not e.fields:
            return Code("{}")
        bound = [False]

        def fields():
            out = []
            for key, v in e.fields:
                name = key if _NAME.match(key) and key not in B.LUA_KEYWORDS else "[%s]" % lua_string(key)
                if v.kind == "Function":
                    text = self.function_value(v, bind="\0")
                    if text.startswith("method(\0, "):
                        bound[0] = True
                        text = "gm.unbound(" + text[len("method(\0, "):]
                    out.append("%s = %s" % (name, text))
                else:
                    out.append("%s = %s" % (name, self.expr(v).s))
            return out
        items = self.deeper(fields)
        if bound[0]:
            return Code(self.items("gm.struct({ ", items, " })"), P_PREFIX)
        return Code(self.items("{ ", items, " }"))

    def e_Function(self, e):
        text = self.function_value(e)
        return Code(text, P_PREFIX if text.startswith("method(") else P_ATOM)

    # -- names --
    def e_Ident(self, e):
        sym, name = e.sym, e.name
        k = sym.kind
        if k == S.LOCAL:
            if not self.f.visible(sym.lua):
                self.f.missing.add(sym.lua)
            return Code(sym.lua, P_PREFIX)
        if k in (S.SELF, S.BUILTIN, S.UNRESOLVED):
            return Code(self.field(self.self_(), name), P_PREFIX)
        if k == S.STATIC:
            if self.f.info.kind == "constructor":
                return Code(self.field(self.self_(), name), P_PREFIX)
            return Code(self.field(self.static_table(self.f.info), name), P_PREFIX)
        if k == S.GLOBAL:
            return Code(self.field("global", name), P_PREFIX)
        if k == S.KEYWORD:
            if name == "self":
                return Code(self.self_(), P_PREFIX)
            if name == "other":
                return Code(self.other(), P_PREFIX)
            return Code(name, P_PREFIX)
        if k == S.ARGUMENT:
            if name.startswith("argument") and name[8:].isdigit():
                return Code("argument[%s]" % name[8:], P_PREFIX)
            return Code(name, P_PREFIX)
        if k == S.FUNCTION:
            info = sym.info
            if info.kind == "script" and info.needs_self:
                self.f.needs_current = True
                return Code("gm.callback(%s)" % sym.lua, P_PREFIX)
            return Code(sym.lua, P_PREFIX)
        if k == S.ASSET:
            if sym.asset_kind == "instance":
                return Code("gm.room_instance(%s)" % lua_string(name), P_PREFIX)
            return Code(name, P_PREFIX)
        if k in (S.RUNTIME, S.BUILTIN_GLOBAL):
            return Code(sym.lua or name, P_PREFIX)
        if k == S.ENUM:
            return Code("nil " + _inline_comment("enum " + name), P_UNARY)
        self.note(e, "'%s' is not supported by the runtime" % name)
        return Code("gm.unsupported(%s)" % lua_string(name), P_PREFIX)

    def e_Member(self, e):
        a = e.access
        if a == "enum":
            if e.const is None:
                self.note(e, "enum value %s.%s is not constant" % (e.object.name, e.name))
                return Code("nil " + _inline_comment("%s.%s" % (e.object.name, e.name)), P_UNARY)
            return Code("%s %s" % (lua_number(e.const), _inline_comment("%s.%s" % (e.object.name, e.name))),
                        P_ATOM if e.const >= 0 else P_UNARY)
        if a == "global":
            return Code(self.field("global", e.name), P_PREFIX)
        if a == "object":
            return Code(self.field("first(%s)" % self.expr(e.object).s, e.name), P_PREFIX)
        return Code(self.field(self.expr(e.object).prefix(), e.name), P_PREFIX)

    def e_Index(self, e):
        base = self.expr(e.object)
        if e.accessor == "#":
            args = ", ".join(self.index(i) for i in e.indices)
            return Code("%s[%s]" % (base.prefix(), args.replace(", ", "][", 1)), P_PREFIX)
        if e.accessor in ("?", "$"):
            i = e.indices[0]
            if i.kind == "String":
                return Code(self.field(base.prefix(), i.value), P_PREFIX)
            return Code("%s[%s]" % (base.prefix(), self.expr(i).s), P_PREFIX)
        return Code(base.prefix() + "".join("[%s]" % self.index(i) for i in e.indices), P_PREFIX)

    # -- operators --
    def e_Unary(self, e):
        if e.op == "!":
            return self.cond(e)
        code = self.numeric(e.operand)
        if e.op == "+":
            return code
        if e.op == "~":
            return Code("gm.bnot(%s)" % code.s, P_PREFIX)
        s = code.at(P_UNARY)
        return Code("-(%s)" % s if s.startswith("-") else "-" + s, P_UNARY)

    def e_Binary(self, e):
        if e.op in ("&&", "||"):
            return self.logic(e)
        # left-deep chains are walked without recursion
        spine = []
        while e.kind == "Binary" and e.op not in ("&&", "||"):
            spine.append(e)
            e = e.left
        left_node, left = e, self.expr(e)
        for n in reversed(spine):
            if n.op in ("==", "!="):
                left = self.equal(left, left_node, self.expr(n.right), n.right, n.op == "!=")
            elif n.op == "^^":
                l, r = self.boolean(left, left_node), self.boolean(self.expr(n.right), n.right)
                left = Code("%s ~= %s" % (l.at(P_CMP + 1), r.at(P_CMP + 1)), P_CMP)
            elif n.op == "??":
                left = self.coalesce(left, left_node, n.right)
            else:
                left = self.binary(n.op, left, _mask(left_node), self.expr(n.right), _mask(n.right))
            left_node = n
        return left

    def boolean(self, code, e):
        return code if _mask(e) == T.BOOL else Code("truthy(%s)" % code.s, P_PREFIX)

    def binary(self, op, a, ma, b, mb):
        """Arithmetic, bitwise and ordering operators on translated operands."""
        if op == "+":
            n = T.NUM | T.BOOL | T.NIL
            if ma == T.STR or mb == T.STR:
                return Code("%s .. %s" % (a.at(P_CONCAT), b.at(P_CONCAT)), P_CONCAT)
            if ma & ~n and mb & ~n:
                return Code("gm.add(%s, %s)" % (a.s, b.s), P_PREFIX)
        a, b = self.number(a, ma), self.number(b, mb)
        if op in _CMP:
            return Code("%s %s %s" % (a.at(P_CMP + 1), op, b.at(P_CMP + 1)), P_CMP)
        if op in _BITOPS:
            return Code("gm.%s(%s, %s)" % (_BITOPS[op], a.s, b.s), P_PREFIX)
        if op == "div":
            return Code("gm.div(%s, %s)" % (a.s, b.s), P_PREFIX)
        if op in ("mod", "%"):
            return Code("math.fmod(%s, %s)" % (a.s, b.s), P_PREFIX)
        p = P_ADD if op in "+-" else P_MUL
        return Code("%s %s %s" % (a.at(p), op, b.at(p + 1)), p)

    def equal(self, a, ea, b, eb, negate=False):
        """`==`. GML compares true with 1 as equal, and numbers with a small tolerance."""
        ma, mb = _mask(ea), _mask(eb)
        # flag == true, flag == false
        for x, mx, lit in ((a, ma, eb), (b, mb, ea)):
            if lit.kind == "Literal" and isinstance(lit.value, bool) and mx == T.BOOL:
                if lit.value != negate:
                    return x
                return Code("not " + x.at(P_UNARY), P_UNARY)
        plain = T.INT | T.STR | T.OBJ | T.NIL | T.ARR
        numbers = T.NUM | T.BOOL
        if (not (ma | mb) & ~plain or ma == mb == T.BOOL or not ma & numbers or not mb & numbers):
            return Code("%s %s %s" % (a.at(P_CMP + 1), "~=" if negate else "==", b.at(P_CMP + 1)), P_CMP)
        return Code("gm.%s(%s, %s)" % ("ne" if negate else "eq", a.s, b.s), P_PREFIX)

    def coalesce(self, left, left_node, right):
        r = self.expr(right)
        if not _mask(left_node) & T.BOOL:
            return Code("%s or %s" % (left.at(P_OR), r.at(P_OR)), P_OR)
        return self.closure(["local v = " + left.s, "if v ~= nil then return v end", "return " + r.s])

    def closure(self, lines):
        """An expression that needs statements: a function called on the spot."""
        pad = INDENT * (self.depth + 1)
        if all("\n" not in l for l in lines) and sum(map(len, lines)) < 90:
            return Code("(function() %s end)()" % " ".join(lines), P_PREFIX)
        return Code("(function()\n%s\n%send)()" % ("\n".join(pad + l for l in lines), INDENT * self.depth), P_PREFIX)

    # Values that Lua treats as true, so that `c and a or b` picks the right one.
    @staticmethod
    def always_true(e):
        return not _mask(e) & (T.BOOL | T.NIL) or (e.kind == "Literal" and e.value is True)

    def ternary_inline(self, e):
        return self.always_true(e.then) or self.always_true(e.else_)

    def e_Ternary(self, e):
        c, a, b = self.cond(e.cond), self.expr(e.then), self.expr(e.else_)
        if self.always_true(e.then):
            return Code("%s and %s or %s" % (c.at(P_AND), a.at(P_AND + 1), b.at(P_OR)), P_OR)
        if self.always_true(e.else_):
            return Code("not %s and %s or %s" % (c.at(P_UNARY), b.at(P_AND + 1), a.at(P_OR)), P_OR)
        return self.closure(["if %s then return %s end" % (c.s, a.s), "return " + b.s])

    def e_Prefix(self, e):
        return self.increment(e, post=False)

    def e_Postfix(self, e):
        return self.increment(e, post=True)

    def increment(self, e, post):
        """++ and -- inside an expression."""
        t, d = e.target, "1" if e.op == "++" else "-1"
        fn = "gm.post_add" if post else "gm.pre_add"
        if t.kind == "Member" and t.access != "object":
            base = "global" if t.access == "global" else self.expr(t.object).s
            return Code("%s(%s, %s, %s)" % (fn, base, lua_string(t.name), d), P_PREFIX)
        if t.kind == "Index" and len(t.indices) == 1 and t.accessor != "#":
            return Code("%s(%s, %s, %s)" % (fn, self.expr(t.object).s, self.index(t.indices[0]), d), P_PREFIX)
        code = self.expr(t).s
        if t.kind == "Ident" and t.sym.kind != S.LOCAL and "." in code:
            base, _, name = code.rpartition(".")
            return Code("%s(%s, %s, %s)" % (fn, base, lua_string(name), d), P_PREFIX)
        step = "%s %s 1" % (code, "+" if e.op == "++" else "-")
        if t.kind != "Ident":
            obj = self.expr(t.object).s if t.kind == "Member" else None
            if obj is None:
                self.note(e, "%s on this expression" % e.op)
                return Code("gm.unsupported(%s)" % lua_string(e.op), P_PREFIX)
            if post:
                return self.closure(["local v = " + code, "gm.set(%s, %s, v + %s)" % (obj, lua_string(t.name), d),
                                     "return v"])
            return self.closure(["local v = " + step, "gm.set(%s, %s, v)" % (obj, lua_string(t.name)), "return v"])
        if post:
            return self.closure(["local v = " + code, "%s = %s" % (code, step), "return v"])
        return self.closure(["%s = %s" % (code, step), "return " + code])

    # -- calls --
    def args(self, e):
        return [self.expr(a).s for a in e.args]

    def call_text(self, fn, args):
        # a function literal at the end reads best unbroken; long lists of arguments are split
        if any("\n" in a for a in args) or len(fn) + sum(len(a) + 2 for a in args) <= WIDTH:
            return "%s(%s)" % (fn, ", ".join(args))
        return self.items(fn + "(", args, ")")

    def e_Call(self, e):
        callee = e.callee
        if callee.kind != "Ident":
            return Code(self.call_text(self.expr(callee).prefix(), self.args(e)), P_PREFIX)
        sym, name = callee.sym, callee.name
        if sym.kind == S.FUNCTION:
            info = sym.info
            args = self.args(e)
            if info.kind == "script":
                self.f.needs_current = True     # it may use gm.current; keep it right in methods
                if info.needs_self:
                    args.insert(0, self.self_())
                return Code(self.call_text(sym.lua, args), P_PREFIX)
            return Code(self.call_text("gm.new", [sym.lua] + args), P_PREFIX)
        if sym.kind == S.RUNTIME:
            return self.runtime_call(e, sym, name)
        if sym.kind == S.UNSUPPORTED:
            self.note(e, "function '%s' is not supported by the runtime" % name)
            return Code(self.call_text("gm.unsupported", [lua_string(name)] + self.args(e)), P_PREFIX)
        if sym.kind == S.ASSET:
            self.note(e, "'%s' is not a function" % name)
            return Code(self.call_text("gm.unsupported", [lua_string(name)] + self.args(e)), P_PREFIX)
        return Code(self.call_text(self.expr(callee).prefix(), self.args(e)), P_PREFIX)

    def runtime_call(self, e, sym, name):
        if self.rt.uses_current(name):
            self.f.needs_current = True
        special = getattr(self, "c_" + name, None)
        if special is not None:
            code = special(e)
            if code is not None:
                return code
        flags = BOOL_PARAMS.get(name, ())
        args = []
        for i, a in enumerate(e.args):
            m = _mask(a)
            if i in flags and m & ~(T.BOOL | T.NIL):
                if a.kind == "Number":
                    args.append("true" if a.value > 0.5 else "false")
                elif name in ("array_sort", "ds_list_sort") and m & T.OBJ:
                    args.append(self.expr(a).s)     # a comparison function
                else:
                    args.append("truthy(%s)" % self.expr(a).s)
            elif name in NUM_PARAMS:
                args.append(self.numeric(a).s)
            else:
                args.append(self.expr(a).s)
        return Code(self.call_text(sym.lua or name, args), P_PREFIX)

    def c_event_inherited(self, e):
        u = self.unit_
        if u.kind != "event" or self.f.info is not u.info:
            self.note(e, "event_inherited() outside an event")
            return Code('gm.unsupported("event_inherited")', P_PREFIX)
        if isinstance(u.event, tuple):
            return Code("gm.inherited_collision(%s, %s, %s, other)" % (u.obj, lua_string(u.event[1]), self.self_()),
                        P_PREFIX)
        return Code("inherited(%s, %s, %s)" % (u.obj, lua_string(u.event or ""), self.self_()), P_PREFIX)

    def c_method(self, e):
        if len(e.args) != 2:
            return None
        ctx, fn = e.args
        if fn.kind == "Function":
            return Code(self.function_value(fn, bind=self.expr(ctx).s), P_PREFIX)
        return Code("gm.rebind(%s, %s)" % (self.expr(ctx).s, self.expr(fn).s), P_PREFIX)

    def c_script_execute(self, e):
        if e.args and e.args[0].kind == "Ident" and e.args[0].sym.kind == S.FUNCTION:
            return self.e_Call(Node("Call", e.line, e.col, callee=e.args[0], args=e.args[1:]))
        return None

    def e_New(self, e):
        return Code(self.call_text("gm.new", [self.expr(e.callee).s] + self.args(e)), P_PREFIX)
