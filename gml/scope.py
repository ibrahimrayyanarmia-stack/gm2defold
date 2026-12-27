"""Semantic pass: resolve every identifier of a GameMaker project.

    from gml.project import load_project
    from gml.scope import analyze

    proj = load_project("path/to/MyGame")
    a = analyze(proj)                    # annotates the ASTs in place
    a.functions["scr_move"].needs_self   # does the script function use its caller's instance?
    for d in a.diagnostics: print(d)     # unsupported built-ins, unresolved names, ...

After `analyze`, every `Ident` node has a `sym` attribute (a `Symbol`) saying what the name is
(declarations are not Ident nodes: `VarDecl` and `Param` nodes get `lua`, their Lua name):

    kind            meaning                                       Lua (for the code generator)
    local           var / parameter / catch variable              local  (sym.lua is the Lua name)
    static          static variable of a function                 per-function upvalue
    self            variable of the current self                  self.name
                    (instance variable, struct field, method)
    builtin         built-in instance variable (x, image_index)   self.name
    global          globalvar or script-level variable            global.name
    builtin_global  built-in global variable (room, mouse_x)      bare global
    argument        argument0..15 / argument / argument_count
    keyword         self other global all noone
    enum            enum name (the Member node carries the value)
    function        user script function or constructor           global function (sym.lua)
    asset           sprite, sound, room, object, ...              bare global (sym.asset_kind)
    runtime         GML function or constant the runtime has      bare global
    unsupported     GML built-in the runtime doesn't have         (reported)
    unresolved      read, but never assigned anywhere             self.name (reported)

`Member` nodes get an `access` attribute: "enum" (and `const`, the member value), "global"
(`global.x`), "object" (`objX.x`: first instance on read, all instances on write), "self",
"other", or "field" (instance id / struct expression).

Every function gets a `FunctionInfo` (`node.info`, and `unit.info` for the code unit's top level)
with its locals, statics and how it uses `self`:

    uses_self     reads or writes variables of its caller's self (directly or in a method it creates)
    uses_other    uses `other` outside a `with` (the caller's other)
    uses_current  calls a runtime function that acts on the current instance (place_meeting, ...)
    needs_self    uses_self, or calls (outside any `with`) a script function that needs_self

Only script functions (kind "script") have an implicit caller self; events, instance code and
constructors always have one.
"""
import sys

from . import builtins as B

LOCAL, STATIC, SELF, BUILTIN, GLOBAL, BUILTIN_GLOBAL = (
    "local", "static", "self", "builtin", "global", "builtin_global")
ARGUMENT, KEYWORD, ENUM, FUNCTION, ASSET, RUNTIME = (
    "argument", "keyword", "enum", "function", "asset", "runtime")
UNSUPPORTED, UNRESOLVED = "unsupported", "unresolved"

KINDS = (LOCAL, STATIC, SELF, BUILTIN, GLOBAL, BUILTIN_GLOBAL, ARGUMENT, KEYWORD, ENUM, FUNCTION,
         ASSET, RUNTIME, UNSUPPORTED, UNRESOLVED)

# Functions that take a variable name as a string literal: count the name as assigned.
_SETTERS = {"variable_instance_set": 1, "variable_struct_set": 1, "struct_set": 1,
            "variable_global_set": 0}


class Symbol:
    __slots__ = ("kind", "name", "lua", "info", "asset_kind", "supported", "write")

    def __init__(self, kind, name, lua=None, info=None, asset_kind=None, supported=True, write=False):
        self.kind, self.name, self.lua, self.info = kind, name, lua, info
        self.asset_kind, self.supported, self.write = asset_kind, supported, write

    def __repr__(self):
        extra = ""
        if self.lua and self.lua != self.name:
            extra += " lua=" + self.lua
        if self.asset_kind:
            extra += " " + self.asset_kind
        if not self.supported:
            extra += " unsupported"
        return "<%s %s%s>" % (self.kind, self.name, extra)


class Diagnostic:
    """severity: "error" | "warning" | "info"; code: short kebab-case category."""

    def __init__(self, severity, code, message, file=None, line=0, name=None):
        self.severity, self.code, self.message = severity, code, message
        self.file, self.line, self.name = file, line, name

    def __str__(self):
        where = "%s:%d: " % (self.file, self.line) if self.file else ""
        return "%s%s: %s [%s]" % (where, self.severity, self.message, self.code)

    __repr__ = __str__


class Frame:
    """What `self` is while some code runs.

    kind: "instance" (event, instance code, with body), "caller" (script function: the calling
    instance), "struct" (constructor or struct literal), "global" (script top level), "room"
    (room creation code)."""

    def __init__(self, kind, obj=None, with_=False):
        self.kind, self.obj, self.with_ = kind, obj, with_
        self.used = False           # self is read or written
        self.used_other = False     # `other` outside a with
        self.uses_current = False   # calls an implicit-self runtime function
        self.calls = set()          # script FunctionInfos called with this frame as self
        self.fields = set()         # names assigned on this self (struct frames)


class FunctionInfo:
    """kind: "script" (function declared at script top level), "constructor", "method" (function
    expression or nested declaration, bound to the self it was created in), or, for a code unit's
    top level, "event" | "instance" | "room" | "toplevel" (script top-level code)."""

    def __init__(self, kind, name, node, unit, frame, parent=None):
        self.kind, self.name, self.node, self.unit = kind, name, node, unit
        self.frame, self.parent = frame, parent
        self.params = []
        self.locals = {}        # GML name -> Lua name (params included)
        self.statics = set()
        self.lua = name
        self.referenced = False  # used as a value (callback, method(), script_execute)
        self.uses_arguments = False     # uses argument0, argument[i] or argument_count
        self.needs_self = False

    @property
    def uses_self(self):
        return self.frame.used

    @property
    def uses_other(self):
        return self.frame.used_other

    @property
    def uses_current(self):
        return self.frame.uses_current

    @property
    def line(self):
        return self.node.line if self.node is not None else 0

    def __repr__(self):
        return "<FunctionInfo %s %s>" % (self.kind, self.name)


class Analysis:
    def __init__(self, project, runtime):
        self.project, self.runtime = project, runtime
        self.functions = {}     # script function / constructor name -> FunctionInfo
        self.enums = {}         # enum name -> {member: value or None}
        self.globalvars = set()
        self.globals = set()    # names assigned as globals (global.x, globalvar, script top level)
        self.assigned = set()   # every variable name the project assigns (self vars, fields)
        self.object_vars = {}   # object -> names assigned on its instances (own code + Variable Definitions)
        self.diagnostics = []
        self.counts = {k: 0 for k in KINDS}

    def object_variables(self, obj):
        """Variables of an object's instances, including those of its ancestors."""
        out = set()
        for o in self.project.ancestors(obj):
            out |= self.object_vars.get(o, set())
        return out

    def by_code(self):
        out = {}
        for d in self.diagnostics:
            out.setdefault(d.code, []).append(d)
        return out


# ---------------------------------------------------------------------------------------------
# Constant evaluation (enum values)

def _const(node, enums):
    k = node.kind
    if k == "Number":
        return node.value
    if k == "Literal" and isinstance(node.value, bool):
        return 1 if node.value else 0
    if k == "Unary":
        v = _const(node.operand, enums)
        if v is None:
            return None
        return {"-": lambda: -v, "+": lambda: v, "~": lambda: ~int(v), "!": lambda: int(not v)}[node.op]()
    if k == "Binary":
        a, b = _const(node.left, enums), _const(node.right, enums)
        if a is None or b is None:
            return None
        try:
            return _BINOPS[node.op](a, b)
        except (KeyError, ZeroDivisionError, TypeError, ValueError):
            return None
    if k == "Member" and node.object.kind == "Ident" and node.object.name in enums:
        return enums[node.object.name].get(node.name)
    return None


def _num(v):
    return int(v) if isinstance(v, float) and v.is_integer() else v


_BINOPS = {
    "+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b,
    "/": lambda a, b: _num(a / b), "div": lambda a, b: int(a / b),
    "mod": lambda a, b: a - b * int(a / b),
    "<<": lambda a, b: int(a) << int(b), ">>": lambda a, b: int(a) >> int(b),
    "&": lambda a, b: int(a) & int(b), "|": lambda a, b: int(a) | int(b),
    "^": lambda a, b: int(a) ^ int(b),
}


def _collect_enums(project):
    """{enum: {member: value}}, evaluated to a fixpoint so enums may refer to each other."""
    decls = {}
    for u in project.units():
        for n in u.program.walk():
            if n.kind == "Enum":
                decls[n.name] = n
    enums = {name: {m.name: None for m in node.members} for name, node in decls.items()}
    for _ in range(len(decls) + 1):
        changed = False
        for name, node in decls.items():
            prev = -1
            for m in node.members:
                v = _const(m.value, enums) if m.value is not None else (
                    prev + 1 if prev is not None else None)
                if v is not None:
                    v = _num(v)
                if enums[name][m.name] != v:
                    enums[name][m.name] = v
                    changed = True
                prev = v
        if not changed:
            break
    return enums


# ---------------------------------------------------------------------------------------------
# Resolver

class _Resolver:
    """Walks one code unit. `final` is False for the first (collecting) pass."""

    def __init__(self, a, unit, final):
        self.a, self.unit, self.final = a, unit, final
        self.rt = a.runtime
        self.func = None
        self.frames = []

    # -- entry -----------------------------------------------------------------------------
    def run(self):
        u = self.unit
        fkind = {"event": "instance", "instance": "instance", "script": "global", "room": "room"}[u.kind]
        frame = Frame(fkind, obj=u.obj)
        top = FunctionInfo("toplevel" if u.kind == "script" else u.kind, u.name, None, u, frame)
        u.info = top
        self.func, self.frames = top, [frame]
        self.stmts(u.program.body)

    # -- diagnostics -------------------------------------------------------------------------
    def diag(self, severity, code, msg, node, name=None):
        if self.final:
            self.a.diagnostics.append(Diagnostic(severity, code, msg, self.unit.where,
                                                 node.line if node is not None else 0, name))

    # -- statements --------------------------------------------------------------------------
    def stmts(self, body):
        for s in body:
            self.stmt(s)

    def stmt(self, s):
        if s is None:
            return
        k = s.kind
        if k == "Block":
            self.stmts(s.body)
        elif k == "Var":
            for d in s.decls:
                if d.value is not None:
                    self.expr(d.value)
                self.declare(d.name, d)
        elif k == "Static":
            for d in s.decls:
                if d.value is not None:
                    self.expr(d.value)
                self.func.statics.add(d.name)
                if self.frames[-1].kind == "struct":
                    self.frames[-1].fields.add(d.name)
                    self.a.assigned.add(d.name)
        elif k == "If":
            while s is not None and s.kind == "If":
                self.expr(s.cond)
                self.stmt(s.then)
                s = s.else_
            self.stmt(s)
        elif k in ("While",):
            self.expr(s.cond)
            self.stmt(s.body)
        elif k in ("DoUntil", "DoWhile"):
            self.stmt(s.body)
            self.expr(s.cond)
        elif k == "For":
            self.stmt(s.init)
            if s.cond is not None:
                self.expr(s.cond)
            self.stmt(s.body)
            self.stmt(s.step)
        elif k == "Repeat":
            self.expr(s.count)
            self.stmt(s.body)
        elif k == "Switch":
            self.expr(s.expr)
            for c in s.cases:
                if c.test is not None:
                    self.expr(c.test)
                self.stmts(c.body)
        elif k == "With":
            self.with_(s)
        elif k in ("Return", "Throw"):
            if s.value is not None:
                self.expr(s.value)
        elif k == "Try":
            self.stmt(s.body)
            if s.catch_var:
                self.declare(s.catch_var, s)
            self.stmt(s.catch_body)
            self.stmt(s.finally_body)
        elif k == "FunctionDecl":
            self.function(s, decl=True)
        elif k == "Assign":
            self.expr(s.value)
            self.target(s.target, s.op != "=")
        elif k == "ExprStmt":
            self.expr(s.expr)
        elif k == "Delete":
            self.expr(s.target)
        # Break, Continue, Exit, GlobalVar, Enum, Unparsed: nothing to resolve

    def declare(self, name, node):
        """Make `name` a local of the current function from here on. VarDecl and Param nodes get
        `lua` (the Lua name); a Try node gets `catch_lua`."""
        if name not in self.func.locals:
            lua = B.lua_safe(name)
            self.func.locals[name] = lua
            if lua != name:
                self.diag("info", "renamed", "local '%s' is a Lua keyword or reserved name; "
                          "renamed to '%s'" % (name, lua), node, name)
        if node.kind == "Try":
            node.catch_lua = self.func.locals[name]
        else:
            node.lua = self.func.locals[name]

    def with_(self, s):
        self.expr(s.target)
        t = s.target
        obj = None
        if t.kind == "Ident" and getattr(t, "sym", None) is not None and t.sym.asset_kind == "object":
            obj = t.name
        s.target_object = obj
        self.frames.append(Frame("instance", obj=obj, with_=True))
        self.stmt(s.body)
        self.frames.pop()

    # -- functions ---------------------------------------------------------------------------
    def function(self, node, decl, struct_frame=None):
        outer_func, outer_frames = self.func, self.frames
        top_script = (decl and outer_func.kind == "toplevel" and outer_func.node is None
                      and len(outer_frames) == 1)
        if node.constructor:
            kind, frame = "constructor", Frame("struct")
        elif top_script:
            kind, frame = "script", Frame("caller")
        elif struct_frame is not None:
            kind, frame = "method", struct_frame
        else:
            kind, frame = "method", outer_frames[-1]
        info = FunctionInfo(kind, node.name, node, self.unit, frame, parent=outer_func)
        if top_script:      # global script function or constructor
            known = self.a.functions.get(node.name)
            if known is not None and known.node is node:
                info = known        # keep the pre-collected info (pass 2)
                info.frame = frame
                info.locals, info.statics, info.params = {}, set(), []
            elif self.final is False and node.name:
                self.a.functions.setdefault(node.name, info)
        node.info = info
        self.func, self.frames = info, [frame]
        for p in node.params:
            if p.default is not None:
                self.expr(p.default)
            info.params.append(p.name)
            self.declare(p.name, p)
        if node.parent is not None:     # constructor inheritance: `: Parent(args)`
            self.call(node.parent, new=True)
        self.stmts(node.body.body)
        self.func, self.frames = outer_func, outer_frames
        if decl and not top_script and node.name:
            # `function foo() {}` inside an event or constructor is a method variable of self
            self.assign_name(node.name)
        return info

    # -- assignment targets ------------------------------------------------------------------
    def assign_name(self, name):
        f = self.frames[-1]
        if f.kind == "global":
            self.a.globals.add(name)
            return
        self.a.assigned.add(name)
        f.fields.add(name)
        if f.kind == "instance" and f.obj:
            self.a.object_vars.setdefault(f.obj, set()).add(name)

    def target(self, t, reads):
        k = t.kind
        if k == "Ident":
            self.ident(t, write=True, read=reads)
        elif k == "Index":
            base = t.object
            if base.kind == "Ident":
                self.ident(base, write=True, read=True)    # `a[i] = v` creates a
            else:
                self.expr(base)
            for i in t.indices:
                self.expr(i)
        elif k == "Member":
            self.member(t, write=True)
        else:
            self.expr(t)

    # -- expressions -------------------------------------------------------------------------
    def expr(self, e):
        if e is None:
            return
        k = e.kind
        if k == "Ident":
            self.ident(e)
        elif k == "Call":
            self.call(e)
        elif k == "New":
            self.call(e, new=True)
        elif k == "Member":
            self.member(e)
        elif k == "Index":
            self.expr(e.object)
            for i in e.indices:
                self.expr(i)
        elif k == "Binary":
            # long `a + b + c + ...` chains are left-deep: walk the spine without recursion
            spine = []
            while e.kind == "Binary":
                spine.append(e.right)
                e = e.left
            self.expr(e)
            for r in reversed(spine):
                self.expr(r)
        elif k == "Unary":
            self.expr(e.operand)
        elif k in ("Prefix", "Postfix"):
            self.target(e.target, True)
        elif k == "Ternary":
            self.expr(e.cond)
            self.expr(e.then)
            self.expr(e.else_)
        elif k == "Template":
            for p in e.parts:
                self.expr(p)
        elif k == "Array":
            for i in e.items:
                self.expr(i)
        elif k == "Struct":
            self.struct(e)
        elif k == "Function":
            self.function(e, decl=False)
        # Number, String, Literal: nothing

    def struct(self, e):
        frame = Frame("struct")
        for key, v in e.fields:
            frame.fields.add(key)
            self.a.assigned.add(key)
        for key, v in e.fields:
            if v.kind == "Function":
                self.function(v, decl=False, struct_frame=frame)
            else:
                self.expr(v)

    def member(self, e, write=False):
        obj = e.object
        self.expr(obj)
        access = "field"
        if obj.kind == "Ident":
            sym = getattr(obj, "sym", None)
            if sym is not None:
                if sym.kind == KEYWORD:
                    access = {"global": "global", "self": "self", "other": "other"}.get(sym.name, "field")
                elif sym.kind == ENUM:
                    access = "enum"
                elif sym.kind == ASSET and sym.asset_kind == "object":
                    access = "object"
        e.access = access
        if access == "enum":
            members = self.a.enums.get(obj.name, {})
            e.const = members.get(e.name)
            if e.name not in members:
                self.diag("error", "unknown-enum-member", "enum %s has no member '%s'" % (obj.name, e.name),
                          e, "%s.%s" % (obj.name, e.name))
            elif e.const is None:
                self.diag("warning", "enum-value", "value of %s.%s is not a constant expression" % (
                    obj.name, e.name), e, "%s.%s" % (obj.name, e.name))
            return
        if write:
            if access == "global":
                self.a.globals.add(e.name)
            else:
                self.a.assigned.add(e.name)
                if access == "object":
                    self.a.object_vars.setdefault(obj.name, set()).add(e.name)
                elif access == "self":
                    self.assign_name(e.name)
        elif access == "global" and self.final and e.name not in self.a.globals:
            self.diag("warning", "unassigned-global", "global.%s is read but never assigned" % e.name,
                      e, "global." + e.name)

    def call(self, e, new=False):
        callee = e.callee
        if callee.kind == "Ident":
            self.ident(callee, called=True, new=new)
            sym = callee.sym
            if sym.kind == FUNCTION and sym.info is not None and not new:
                frame = self.frames[-1]
                frame.calls.add(sym.info)
            elif sym.kind == RUNTIME and self.rt.uses_current(callee.name):
                self.frames[-1].uses_current = True
            if callee.name in _SETTERS:
                i = _SETTERS[callee.name]
                if len(e.args) > i and e.args[i].kind == "String":
                    name = e.args[i].value
                    (self.a.globals if callee.name == "variable_global_set" else self.a.assigned).add(name)
        else:
            self.expr(callee)
        # method(struct, function() {...}): the function's self is that struct
        rebound = (callee.kind == "Ident" and callee.name == "method" and callee.sym.kind == RUNTIME
                   and len(e.args) == 2 and e.args[1].kind == "Function"
                   and not (e.args[0].kind == "Ident" and e.args[0].name in ("self", "id")))
        for i, arg in enumerate(e.args):
            if rebound and i == 1:
                self.function(arg, decl=False, struct_frame=Frame("struct"))
            else:
                self.expr(arg)

    # -- identifiers -------------------------------------------------------------------------
    def mark_self(self, frame=None):
        (frame or self.frames[-1]).used = True

    def ident(self, node, write=False, read=True, called=False, new=False):
        sym = self.resolve(node, node.name, write, called, new)
        sym.write = write
        node.sym = sym
        self.a.counts[sym.kind] += 1
        if write:
            if sym.kind == GLOBAL:
                self.a.globals.add(node.name)
            elif sym.kind in (SELF, UNRESOLVED):
                self.assign_name(node.name)
        return sym

    def resolve(self, node, name, write, called, new):
        a, rt, func = self.a, self.rt, self.func
        frame = self.frames[-1]

        if name in func.locals:
            return Symbol(LOCAL, name, func.locals[name])
        if name in func.statics:
            return Symbol(STATIC, name, B.lua_safe(name))
        if name in B.ARGUMENT_VARS:
            func.uses_arguments = True
            return Symbol(ARGUMENT, name)
        if name in B.KEYWORD_IDENTS:
            if name == "self":
                self.mark_self()
            elif name == "other":
                if frame.with_ and len(self.frames) > 1:
                    self.mark_self(self.frames[-2])
                else:
                    frame.used_other = True
            return Symbol(KEYWORD, name)
        if name in a.globalvars:
            return Symbol(GLOBAL, name)
        if name in a.enums and not write:
            return Symbol(ENUM, name)

        if called or new:
            return self.resolve_call(node, name, new)

        if name in B.INSTANCE_VARS and frame.kind not in ("struct", "global"):
            self.mark_self()
            supported = name in B.RUNTIME_INSTANCE_VARS
            if not supported:
                self.diag("warning", "unsupported-variable",
                          "built-in instance variable '%s' is not supported by the runtime" % name, node, name)
            return Symbol(BUILTIN, name, supported=supported)
        if name in B.GLOBAL_VARS:
            supported = rt.has(name)
            if not supported:
                self.diag("warning", "unsupported-variable",
                          "built-in global variable '%s' is not supported by the runtime" % name, node, name)
            return Symbol(BUILTIN_GLOBAL, name, supported=supported)
        if not write:
            f = a.functions.get(name)
            if f is not None:
                f.referenced = True
                return Symbol(FUNCTION, name, f.lua, info=f)
            kind = a.project.assets.get(name)
            if kind is not None:
                return Symbol(ASSET, name, asset_kind=kind)
            if rt.has(name):
                return Symbol(RUNTIME, name, rt.lua_name(name))
            if B.is_constant_name(name) and name not in a.assigned:
                self.diag("warning", "unsupported-constant",
                          "built-in constant '%s' is not supported by the runtime" % name, node, name)
                return Symbol(UNSUPPORTED, name, supported=False)
        if frame.kind == "global":
            return Symbol(GLOBAL, name)
        self.mark_self()
        if write or not self.final or name in a.assigned:
            return Symbol(SELF, name)
        self.diag("warning", "unresolved", "'%s' is never assigned anywhere in the project "
                  "(read as an instance variable)" % name, node, name)
        return Symbol(UNRESOLVED, name)

    def resolve_call(self, node, name, new):
        a, rt = self.a, self.rt
        f = a.functions.get(name)
        if f is not None:
            if new and f.kind != "constructor":
                self.diag("warning", "not-a-constructor", "'new %s' but %s is not a constructor" % (name, name),
                          node, name)
            return Symbol(FUNCTION, name, f.lua, info=f)
        if rt.has(name):
            return Symbol(RUNTIME, name, rt.lua_name(name))
        kind = a.project.assets.get(name)
        if kind is not None:
            if kind != "script":
                self.diag("warning", "call-asset", "'%s' is a %s, not a function" % (name, kind), node, name)
            return Symbol(ASSET, name, asset_kind=kind)
        frame = self.frames[-1]
        if frame.kind == "global" and name in a.globals:
            return Symbol(GLOBAL, name)
        if name in a.assigned or name in frame.fields:
            self.mark_self()
            return Symbol(SELF, name)       # method variable
        if name in B.INSTANCE_VARS or name in B.GLOBAL_VARS:
            self.mark_self()
            return Symbol(SELF, name)
        self.diag("error", "unsupported-function",
                  "%s '%s' is not provided by the runtime" % ("constructor" if new else "function", name),
                  node, name)
        return Symbol(UNSUPPORTED, name, supported=False)


# ---------------------------------------------------------------------------------------------

def _collect_globalvars(project):
    names = set()
    for u in project.units():
        for n in u.program.walk():
            if n.kind == "GlobalVar":
                names.update(n.names)
    return names


def _name_clashes(a):
    reserved = B.LUA_GLOBALS | B.RUNTIME_HELPERS | B.LUA_KEYWORDS
    for name, kind in sorted(a.project.assets.items()):
        if kind in ("script", "instance"):
            continue
        if name in reserved:
            a.diagnostics.append(Diagnostic(
                "error", "name-clash", "%s '%s' has the name of a Lua or Defold global, which the "
                "runtime would overwrite" % (kind, name), None, 0, name))
        elif a.runtime.has(name):
            a.diagnostics.append(Diagnostic(
                "warning", "name-clash", "%s '%s' has the name of a runtime function or constant" % (kind, name),
                None, 0, name))


def _needs_self(a):
    """Fixpoint: a script function needs its caller's self if it uses it, or calls (outside any
    with) a script function that does."""
    infos = [f for f in a.functions.values() if f.kind == "script"]
    for f in infos:
        f.needs_self = f.frame.used
    changed = True
    while changed:
        changed = False
        for f in infos:
            if not f.needs_self and any(g.needs_self for g in f.frame.calls if g.kind == "script"):
                f.needs_self = True
                changed = True


def analyze(project, runtime=None):
    """Resolve every identifier of `project` (a parsed gml.project.Project). Returns an Analysis;
    the ASTs are annotated in place (see the module docstring)."""
    rt = runtime or B.load_runtime()
    a = Analysis(project, rt)
    a.enums = _collect_enums(project)
    a.globalvars = _collect_globalvars(project)
    a.globals |= a.globalvars
    for o in project.objects.values():
        a.object_vars.setdefault(o.name, set()).update(o.props)
        a.assigned.update(o.props)

    units = list(project.units())
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 20000))
    try:
        # Pass 1 collects script functions and every assigned name, pass 2 resolves for real.
        for final in (False, True):
            if final:
                for f in a.functions.values():
                    if f.kind in ("script", "constructor"):
                        f.lua = B.lua_safe(f.name, B.LUA_GLOBALS | B.RUNTIME_HELPERS | rt.names)
                a.counts = {k: 0 for k in KINDS}
            for u in units:
                _Resolver(a, u, final).run()
    finally:
        sys.setrecursionlimit(limit)

    for f in a.functions.values():
        if f.lua != f.name:
            a.diagnostics.append(Diagnostic(
                "info", "renamed", "function '%s' has the name of a Lua, Defold or runtime global; "
                "renamed to '%s'" % (f.name, f.lua), f.unit.where, f.line, f.name))
    for u in units:
        for e in u.program.errors:
            a.diagnostics.append(Diagnostic("error", "parse-error", e.msg, u.where, e.line))
    _name_clashes(a)
    _needs_self(a)
    order = {"error": 0, "warning": 1, "info": 2}
    a.diagnostics.sort(key=lambda d: (order[d.severity], d.code, d.file or "", d.line))
    return a
