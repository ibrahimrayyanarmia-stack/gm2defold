"""Type inference for the code generator.

    from gml.types import infer
    infer(analysis)          # after scope.analyze(); annotates the ASTs in place

GML is dynamically typed and converts silently between numbers and booleans; Lua doesn't. The code
generator needs to know, for example, whether `a + b` adds or concatenates, whether `if (n)` tests a
number (0 is true in Lua) and whether `flag == 1` compares a boolean with a number. This pass
answers with a set of possible types per expression, and "anything" (ANY) when it can't tell, in
which case the generator emits a runtime helper that decides while the game runs.

It is a flow-insensitive analysis of the whole project: every local, parameter, function result and
variable *name* (`hp` is one variable for all objects and structs) collects the types of everything
assigned to it, until nothing changes. Arrays share an element variable with everything they are
assigned to. Functions stored in variables are tracked too, so arguments reach the parameters of
methods such as `enemy.next(1)`.

Every expression node gets `node.t`, a bit mask of the constants below. 0 never appears after
`infer` (code that is never reached with a known value is ANY).
"""
from . import scope as S

INT, REAL, BOOL, STR, NIL, OBJ, ARR = 1, 2, 4, 8, 16, 32, 64
EMPTY = 128     # an array that starts empty (`[]`)
MADE = 256      # an array that some expression creates; without it, only `a[i] = v` does
NUM = INT | REAL
ANY = NUM | BOOL | STR | NIL | OBJ | ARR
VALUES = ANY    # the bits that are value types


# --------------------------------------------------------------------------------------------
# What the runtime's functions return. Everything else returns ANY.

def _set(s):
    return frozenset(s.split())


RET_BOOL = _set("""
place_meeting position_meeting place_free place_empty position_empty place_snapped instance_exists
object_exists object_is_ancestor room_exists sprite_exists layer_exists surface_exists file_exists
audio_exists audio_is_playing audio_group_is_loaded keyboard_check keyboard_check_pressed
keyboard_check_released keyboard_check_direct mouse_check_button mouse_check_button_pressed
mouse_check_button_released device_mouse_check_button device_mouse_check_button_pressed
device_mouse_check_button_released mouse_wheel_up mouse_wheel_down gamepad_is_connected
gamepad_button_check gamepad_button_check_pressed is_string is_real is_numeric is_bool is_array
is_struct is_method is_callable is_undefined is_nan is_infinity bool array_contains array_equals
array_any array_all struct_exists variable_struct_exists variable_instance_exists
variable_global_exists ds_exists ds_list_empty ds_map_exists ds_stack_empty ds_queue_empty
string_starts_with string_ends_with point_in_rectangle point_in_circle ini_key_exists
ini_section_exists window_get_fullscreen layer_get_visible is_instanceof
""")
RET_INT = _set("""
round floor ceil sign irandom irandom_range random_get_seed randomize randomise int64
string_length string_pos string_last_pos string_ord_at string_byte_at string_count ord
array_length array_get_index ds_list_size ds_list_find_index ds_map_size ds_grid_width
ds_grid_height ds_stack_size ds_queue_size instance_number make_colour_rgb make_color_rgb
make_colour_hsv make_color_hsv merge_colour merge_color colour_get_red colour_get_green
colour_get_blue color_get_red color_get_green color_get_blue draw_get_colour draw_get_color
draw_get_halign draw_get_valign rectangle_in_rectangle instance_place_list
instance_position_list collision_rectangle_list collision_point_list get_timer
sprite_get_width sprite_get_height sprite_get_number sprite_get_xoffset sprite_get_yoffset
sprite_get_bbox_left sprite_get_bbox_top sprite_get_bbox_right sprite_get_bbox_bottom
window_get_width window_get_height display_get_width display_get_height display_get_gui_width
display_get_gui_height gamepad_get_device_count audio_play_sound audio_play_sound_at
audio_play_sound_on
""")
RET_REAL = _set("""
sqrt sqr power exp ln log2 log10 logn sin cos tan arcsin arccos arctan arctan2 dsin dcos dtan
darcsin darccos darctan darctan2 degtorad radtodeg frac lerp mean dot_product point_distance
point_direction lengthdir_x lengthdir_y angle_difference random random_range real string_width
string_height string_width_ext string_height_ext distance_to_point distance_to_object
camera_get_view_x camera_get_view_y camera_get_view_width camera_get_view_height
camera_get_view_angle device_mouse_x device_mouse_y device_mouse_x_to_gui device_mouse_y_to_gui
window_mouse_get_x window_mouse_get_y draw_get_alpha date_current_datetime layer_get_x layer_get_y
layer_get_depth sprite_get_speed audio_sound_length audio_sound_get_gain game_get_speed
view_get_wport view_get_hport gamepad_axis_value
""")
RET_STR = _set("""
string string_char_at string_copy string_delete string_insert string_upper string_lower
string_repeat string_replace string_replace_all string_digits string_letters
string_lettersdigits string_trim string_format chr ansi_char object_get_name window_get_caption
ini_read_string
""")
RET_OBJ = _set("""
instance_create_depth instance_create_layer instance_copy ds_list_create ds_map_create
ds_grid_create ds_stack_create ds_queue_create
""")
RET_OBJ_OR_NOONE = _set("""
instance_place instance_position instance_find instance_nearest instance_furthest collision_point
collision_rectangle collision_circle collision_line camera_get_view_target room_next room_previous
""")
# Results that have the type of their arguments.
RET_ARGS = _set("abs max min clamp median choose")

# Runtime functions that neither keep their arguments nor change the elements of an array argument.
PURE_PREFIXES = ("draw_", "string", "is_", "audio_", "instance_", "place_", "position_", "collision_",
                 "keyboard_", "mouse_", "show_", "room_", "window_", "camera_", "layer_")
PURE = _set("""
array_length array_get_index array_contains array_equals array_delete array_pop array_shift
array_shuffle_ext array_shuffle array_create array_sort ds_list_size variable_global_exists
variable_instance_exists point_in_rectangle ds_exists
""") | RET_BOOL | RET_INT | RET_REAL | RET_STR

# Built-in instance variables.
BUILTIN_TYPES = {
    "id": OBJ, "object_index": OBJ, "sprite_index": OBJ | INT, "mask_index": OBJ | INT,
    "layer": OBJ | INT, "visible": BOOL, "persistent": BOOL, "solid": BOOL,
    "image_number": INT, "image_blend": INT, "alarm": ARR | MADE,
}
for _n in """x y xprevious yprevious xstart ystart hspeed vspeed direction speed friction gravity
gravity_direction sprite_width sprite_height sprite_xoffset sprite_yoffset image_index image_speed
depth image_xscale image_yscale image_angle image_alpha bbox_left bbox_right bbox_top
bbox_bottom""".split():
    BUILTIN_TYPES[_n] = NUM

GLOBAL_TYPES = {
    "room": OBJ | INT, "room_first": OBJ, "room_last": OBJ, "room_width": INT, "room_height": INT,
    "room_persistent": BOOL, "mouse_x": NUM, "mouse_y": NUM, "keyboard_string": STR,
    "keyboard_lastchar": STR, "keyboard_key": INT, "keyboard_lastkey": INT, "current_time": INT,
    "current_year": INT, "current_month": INT, "current_day": INT, "current_weekday": INT,
    "current_hour": INT, "current_minute": INT, "current_second": INT, "delta_time": INT,
    "room_speed": NUM, "fps": NUM, "fps_real": NUM, "view_enabled": BOOL, "debug_mode": BOOL,
}

# Constants of the runtime that aren't integers.
CONST_TYPES = {"pi": REAL, "infinity": REAL, "undefined": NIL}


# --------------------------------------------------------------------------------------------

class Var:
    """The types a variable, parameter, function result or array element may hold. `elem` is the
    element Var of the arrays it may hold (for structs: the values stored under computed names,
    `s[$ key] = v`); `funcs` the functions."""
    __slots__ = ("mask", "elem", "funcs", "link")

    def __init__(self, mask=0):
        self.mask, self.elem, self.funcs, self.link = mask, None, None, None

    def find(self):
        v = self
        while v.link is not None:
            v = v.link
        return v


class Type:
    """The type of an expression: a mask, the element Var and the known functions."""
    __slots__ = ("mask", "elem", "funcs")

    def __init__(self, mask, elem=None, funcs=None):
        self.mask, self.elem, self.funcs = mask, elem, funcs


T_ANY = Type(ANY)
T_NONE = Type(0)
_CONST = {m: Type(m) for m in (INT, REAL, NUM, BOOL, STR, NIL, OBJ, OBJ | INT)}


def _const(mask):
    return _CONST.get(mask) or Type(mask)


class _Infer:
    def __init__(self, a):
        self.a = a
        self.changed = False
        self.fields = {}    # variable name -> Var (instance variables and struct fields)
        self.globals = {}   # global variable name -> Var
        self.dynamic = Var()    # values stored under computed names in structs that can't be followed
        self.computed = Var()   # all values stored under computed names
        self.info = None        # FunctionInfo being walked

    # -- variables ---------------------------------------------------------------------------
    def field(self, name):
        v = self.fields.get(name)
        if v is None:
            v = self.fields[name] = Var(BUILTIN_TYPES.get(name, 0))
            if name == "alarm":
                v.elem = Var(INT)
        return v

    def glob(self, name):
        v = self.globals.get(name)
        if v is None:
            v = self.globals[name] = Var()
        return v

    def fvar(self, info, name):
        d = info.__dict__.setdefault("tvars", {})
        v = d.get(name)
        if v is None:
            v = d[name] = Var()
        return v

    def ret(self, info):
        return self.fvar(info, "return ")       # not a valid variable name

    def add(self, v, mask):
        v = v.find()
        if mask & ~v.mask:
            v.mask |= mask
            self.changed = True

    def add_funcs(self, v, funcs):
        v = v.find()
        if v.funcs is None:
            v.funcs = set()
        if not funcs <= v.funcs:
            v.funcs |= funcs
            self.changed = True

    def elem(self, v):
        v = v.find()
        if v.elem is None:
            v.elem = Var()
        return v.elem.find()

    def unify(self, a, b):
        while True:
            a, b = a.find(), b.find()
            if a is b:
                return a
            ea, eb = a.elem, b.elem
            b.link = a
            self.changed = True
            a.mask |= b.mask
            if b.funcs:
                a.funcs = (a.funcs or set()) | b.funcs
            if ea is None or eb is None:
                a.elem = ea or eb
                return a
            a, b = ea, eb

    def flow(self, t, v):
        """The value of type `t` is stored in `v`."""
        self.add(v, t.mask)
        if t.funcs:
            self.add_funcs(v, t.funcs)
        r = v.find()
        if t.elem is not None:
            if r.elem is None:
                r.elem = t.elem
                self.changed = True
            else:
                self.unify(r.elem, t.elem)
        elif t.mask & ARR and not t.mask & MADE and r.elem is not None and r is not t.elem:
            self.poison(r.elem)     # an array we know nothing about

    def poison(self, v):
        """Anything may be stored in `v`."""
        seen = set()
        while v is not None:
            v = v.find()
            if id(v) in seen:
                return
            seen.add(id(v))
            self.add(v, ANY)
            v = v.elem

    def escape(self, t):
        """The value goes somewhere the analysis can't follow."""
        if t.elem is not None and t.mask & ARR:
            self.poison(t.elem)
        for f in t.funcs or ():
            for p in f.params:
                self.poison(self.fvar(f, p))

    def read(self, v):
        v = v.find()
        return Type(v.mask, v.elem, v.funcs)

    def read_field(self, name, struct=None):
        """struct: the Type of the struct or instance, None for the current self."""
        t = self.read(self.field(name))
        mask = t.mask | self.dynamic.find().mask
        if struct is None:
            if self.info.frame.kind == "struct":
                mask |= self.computed.find().mask
        elif struct.elem is not None:
            mask |= struct.elem.find().mask
        return Type(mask, t.elem, t.funcs) if mask != t.mask else t

    def store_computed(self, base, t):
        """`base[$ name] = value` where the name isn't a literal."""
        self.flow(Type(t.mask), self.computed)
        self.escape(t)
        b = self.eval(base)
        if b.elem is None and b.mask & VALUES != ANY:
            v = self.place(base)
            if v is not None:
                self.flow(Type(t.mask), self.elem(v))
                return
        self.flow(Type(t.mask), b.elem if b.elem is not None else self.dynamic)

    # -- driver --------------------------------------------------------------------------------
    def run(self):
        project = self.a.project
        for o in project.objects.values():
            for name, value in o.props.items():
                self.add(self.field(name), _prop_mask(value, o.prop_types.get(name)))
        units = list(project.units())
        rounds = 0
        while True:
            self.changed = False
            for u in units:
                self.info = u.info
                self.stmts(u.program.body)
            rounds += 1
            if not self.changed:
                break
        for f in _all_functions(units):
            f.ret_type = self.ret(f).find().mask or NIL
        return rounds

    # -- statements ----------------------------------------------------------------------------
    def stmts(self, body):
        for s in body:
            self.stmt(s)

    def stmt(self, s):
        if s is None:
            return
        k = s.kind
        if k == "Block":
            self.stmts(s.body)
        elif k in ("Var", "Static"):
            for d in s.decls:
                v = self.fvar(self.info, d.name)
                if d.value is not None:
                    self.flow(self.expr(d.value), v)
                    if k == "Static":
                        self.flow(self.expr(d.value), self.field(d.name))
        elif k == "If":
            while s is not None and s.kind == "If":
                self.expr(s.cond)
                self.stmt(s.then)
                s = s.else_
            self.stmt(s)
        elif k in ("While", "DoUntil", "DoWhile"):
            self.expr(s.cond)
            self.stmt(s.body)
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
            self.expr(s.target)
            self.stmt(s.body)
        elif k == "Return":
            t = self.expr(s.value) if s.value is not None else _const(NIL)
            self.flow(t, self.ret(self.info))
        elif k == "Throw":
            self.expr(s.value)
        elif k == "Try":
            self.stmt(s.body)
            if s.catch_var:
                self.poison(self.fvar(self.info, s.catch_var))
            self.stmt(s.catch_body)
            self.stmt(s.finally_body)
        elif k == "FunctionDecl":
            info = self.function(s)
            if info.kind != "script" and info is not self.a.functions.get(s.name):
                self.flow(Type(OBJ, None, {info}), self.field(s.name))
        elif k == "Assign":
            self.assign(s)
        elif k == "ExprStmt":
            self.expr(s.expr)
        elif k == "Delete":
            self.expr(s.target)
            self.store(s.target, _const(NIL))

    def function(self, node):
        info = node.info
        outer, self.info = self.info, info
        for p in node.params:
            if p.default is not None:
                self.flow(self.expr(p.default), self.fvar(info, p.name))
        if node.parent is not None:
            self.expr(node.parent)
        self.stmts(node.body.body)
        self.info = outer
        return info

    def assign(self, s):
        value = self.expr(s.value)
        if s.op == "=":
            self.expr(s.target, reads=False)
            self.store(s.target, value)
        elif s.op == "??=":
            self.expr(s.target)
            self.store(s.target, value)
        else:
            t = self.expr(s.target)
            self.store(s.target, _const(_binary(s.op[:-1], t.mask, value.mask)))

    def store(self, target, t):
        k = target.kind
        if k == "Ident":
            sk = target.sym.kind
            if sk == S.LOCAL:
                self.flow(t, self.fvar(self.info, target.name))
            elif sk == S.STATIC:
                self.flow(t, self.fvar(self.info, target.name))
                self.flow(t, self.field(target.name))
            elif sk == S.GLOBAL:
                self.flow(t, self.glob(target.name))
            elif sk in (S.SELF, S.UNRESOLVED, S.BUILTIN):
                self.flow(t, self.field(target.name))
            else:
                self.escape(t)
        elif k == "Member":
            self.flow(t, self.glob(target.name) if target.access == "global" else self.field(target.name))
        elif k == "Index":
            if target.accessor in ("|", "?", "#"):
                self.escape(t)
            elif target.accessor == "$":
                i = target.indices[0]
                if i.kind == "String":
                    self.flow(t, self.field(i.value))
                else:
                    self.store_computed(target.object, t)
            else:
                base = self.place(target.object)
                if base is None:
                    self.escape(t)
                    return
                for _ in target.indices:
                    self.add(base, ARR)
                    base = self.elem(base)
                self.flow(t, base)

    def place(self, e):
        """The Var behind an assignable expression, or None."""
        k = e.kind
        if k == "Ident":
            sk = e.sym.kind
            if sk in (S.LOCAL, S.STATIC):
                return self.fvar(self.info, e.name)
            if sk == S.GLOBAL:
                return self.glob(e.name)
            if sk in (S.SELF, S.UNRESOLVED, S.BUILTIN):
                return self.field(e.name)
        elif k == "Member":
            return self.glob(e.name) if e.access == "global" else (
                None if e.access == "enum" else self.field(e.name))
        elif k == "Index" and e.accessor is None:
            base = self.place(e.object)
            for _ in e.indices:
                if base is None:
                    return None
                base = self.elem(base)
            return base
        return None

    # -- expressions ---------------------------------------------------------------------------
    def expr(self, e, reads=True):
        t = self.eval(e)
        # The last round leaves the final types on the nodes. NIL alone (only ever undefined) and
        # nothing at all give no usable information.
        m = t.mask
        e.t = m if m & VALUES else (ANY | m)
        return t

    def eval(self, e):
        k = e.kind
        if k == "Number":
            return _const(INT if isinstance(e.value, int) or float(e.value).is_integer() else REAL)
        if k == "String":
            return _const(STR)
        if k == "Literal":
            return _const(NIL if e.value is None else BOOL)
        if k == "Template":
            for p in e.parts:
                self.expr(p)
            return _const(STR)
        if k == "Ident":
            return self.ident(e)
        if k == "Binary":
            spine = []
            while e.kind == "Binary":
                spine.append(e)
                e = e.left
            left = self.expr(e)
            for n in reversed(spine):
                right = self.expr(n.right)
                if n.op == "??":
                    left = self.join(n, Type(left.mask & ~NIL, left.elem, left.funcs), right)
                else:
                    left = _const(_binary(n.op, left.mask, right.mask))
                n.t = left.mask if left.mask & VALUES else ANY
            return left
        if k == "Unary":
            m = self.expr(e.operand).mask
            if e.op == "!":
                return _const(BOOL)
            if e.op == "~":
                return _const(INT)
            return _const(_arith(m, INT))
        if k in ("Prefix", "Postfix"):
            m = _arith(self.expr(e.target).mask, INT)
            self.store(e.target, _const(m))
            return _const(m)
        if k == "Ternary":
            self.expr(e.cond)
            return self.join(e, self.expr(e.then), self.expr(e.else_))
        if k == "Array":
            v = self.node_var(e)
            if e.items:
                for i in e.items:
                    self.flow(self.expr(i), self.elem(v))
                return Type(ARR | MADE, self.elem(v))
            return Type(ARR | MADE | EMPTY, self.elem(v))
        if k == "Struct":
            for key, v in e.fields:
                self.flow(self.expr(v), self.field(key))
            return Type(OBJ, self.elem(self.node_var(e)))
        if k == "Function":
            return Type(OBJ, None, {self.function(e)})
        if k == "Member":
            return self.member(e)
        if k == "Index":
            return self.index(e)
        if k == "Call":
            return self.call(e)
        if k == "New":
            return self.new(e)
        return T_ANY

    def node_var(self, e):
        v = e.__dict__.get("tvar")
        if v is None:
            v = e.tvar = Var()
        return v

    def join(self, e, a, b):
        v = self.node_var(e)
        self.flow(a, v)
        self.flow(b, v)
        return self.read(v)

    def ident(self, e):
        sym = e.sym
        k, name = sym.kind, e.name
        if k in (S.LOCAL, S.STATIC):
            return self.read(self.fvar(self.info, name))
        if k in (S.SELF, S.BUILTIN):
            return self.read_field(name)
        if k == S.GLOBAL:
            return self.read(self.glob(name))
        if k == S.BUILTIN_GLOBAL:
            return _const(GLOBAL_TYPES.get(name, ANY))
        if k == S.FUNCTION:
            return Type(OBJ, None, {sym.info})
        if k == S.ASSET:
            return _const(OBJ)
        if k == S.KEYWORD:
            return _const(INT if name == "noone" else OBJ)
        if k == S.ARGUMENT:
            return _const(INT) if name == "argument_count" else T_ANY
        if k == S.RUNTIME:
            if self.a.runtime.is_function(name):
                return _const(OBJ)
            return _const(CONST_TYPES.get(name, INT))
        return T_ANY

    def member(self, e):
        obj = self.expr(e.object)
        if e.access == "enum":
            return _const(INT if isinstance(e.const, int) else NUM)
        if e.access == "global":
            return self.read(self.glob(e.name))
        return self.read_field(e.name, None if e.access == "self" else obj)

    def index(self, e):
        base = self.expr(e.object)
        for i in e.indices:
            self.expr(i)
        if e.accessor == "$":
            i = e.indices[0]
            return self.read_field(i.value, base) if i.kind == "String" else T_ANY
        if e.accessor is not None:
            return T_ANY
        for _ in e.indices:
            if base.elem is None:
                # nothing is known to be stored in it: an array from elsewhere, or not reached yet
                return T_ANY if base.mask & ARR else T_NONE
            base = self.read(base.elem)
        return base

    def args(self, e):
        return [self.expr(a) for a in e.args]

    def apply(self, info, args):
        """Arguments flow into a known function; returns its result type."""
        for i, p in enumerate(info.params):
            v = self.fvar(info, p)
            if i < len(args):
                self.flow(args[i], v)
            elif info.node.params[i].default is None:
                self.add(v, NIL)
        if info.uses_arguments:
            for t in args:
                self.escape(t)
        if len(args) > len(info.params):
            for t in args[len(info.params):]:
                self.escape(t)
        return self.read(self.ret(info))

    def new(self, e):
        self.expr(e.callee)
        args = self.args(e)
        sym = getattr(e.callee, "sym", None)
        if sym is not None and sym.kind == S.FUNCTION:
            self.apply(sym.info, args)
        else:
            self.invoke(self.expr(e.callee), args)
        return _const(OBJ)

    def invoke(self, callee, args):
        """Call through a variable."""
        if callee.funcs:
            out = [self.apply(f, args) for f in list(callee.funcs)]
            if callee.mask & ~(OBJ | NIL) == 0:
                if len(out) == 1:
                    return out[0]
                mask = 0
                for t in out:
                    mask |= t.mask
                    self.escape(t)
                return Type(mask & ~EMPTY)
        for t in args:
            self.escape(t)
        return T_ANY if callee.mask else T_NONE

    def call(self, e):
        callee = e.callee
        args = self.args(e)
        if callee.kind != "Ident":
            return self.invoke(self.expr(callee), args)
        sym, name = callee.sym, callee.name
        callee.t = OBJ
        if sym.kind == S.FUNCTION:
            return self.apply(sym.info, args)
        if sym.kind != S.RUNTIME:
            return self.invoke(self.expr(callee), args)
        return self.runtime_call(e, name, args)

    def runtime_call(self, e, name, args):
        # functions that store values
        if name in ("array_push", "array_insert") and args:
            v = self.place(e.args[0]) if args[0].elem is None else None
            for t in args[1 if name == "array_push" else 2:]:
                if args[0].elem is not None:
                    self.flow(t, args[0].elem.find())
                elif v is not None:
                    self.add(v, ARR)
                    self.flow(t, self.elem(v))
                else:
                    self.escape(t)
            return _const(NIL)
        if name in ("array_set", "array_get") and args:
            if args[0].elem is not None:
                if name == "array_get":
                    return self.read(args[0].elem)
                if len(args) > 2:
                    self.flow(args[2], args[0].elem.find())
                return _const(NIL)
        if name == "array_resize" and args and args[0].elem is not None:
            self.add(args[0].elem, INT)
            return _const(NIL)
        if name in ("variable_instance_set", "variable_struct_set", "struct_set") and len(args) == 3:
            if e.args[1].kind == "String":
                self.flow(args[2], self.field(e.args[1].value))
            else:
                self.store_computed(e.args[0], args[2])
            return _const(NIL)
        if name == "variable_global_set" and len(args) == 2:
            if e.args[0].kind == "String":
                self.flow(args[1], self.glob(e.args[0].value))
            else:
                for n in self.a.globals:
                    self.poison(self.glob(n))
            return _const(NIL)
        if name == "array_create":
            v = self.node_var(e)
            size0 = e.args and e.args[0].kind == "Number" and e.args[0].value == 0
            if len(args) > 1:
                if args[1].funcs:
                    self.escape(args[1])
                    self.poison(self.elem(v))
                else:
                    self.flow(args[1], self.elem(v))
            elif not size0:
                self.add(self.elem(v), INT)
            return Type(ARR | MADE | (EMPTY if size0 else 0), self.elem(v))
        if name in ("instance_create_layer", "instance_create_depth"):
            return _const(OBJ)      # a struct argument already recorded its fields
        for t in args:
            if t.funcs or not (name in PURE or name in RET_ARGS or name.startswith(PURE_PREFIXES)):
                self.escape(t)
        if name in RET_ARGS:
            if name == "choose":
                v = self.node_var(e)
                for t in args:
                    self.flow(t, v)
                return self.read(v)
            m = 0
            for t in args:
                m |= _arith(t.mask, INT)
            return _const(m)
        if name == "string_split":
            v = self.node_var(e)
            self.add(self.elem(v), STR)
            return Type(ARR | MADE, self.elem(v))
        for names, mask in ((RET_BOOL, BOOL), (RET_INT, INT), (RET_REAL, NUM), (RET_STR, STR),
                            (RET_OBJ, OBJ), (RET_OBJ_OR_NOONE, OBJ | INT)):
            if name in names:
                return _const(mask)
        return T_ANY


# --------------------------------------------------------------------------------------------

def _arith(a, b):
    """Result of a numeric operation: whole when both sides are whole, 0 while a side is unknown."""
    if not (a & VALUES and b & VALUES):
        return 0
    return INT if (a | b) & VALUES & ~(INT | BOOL | NIL) == 0 else NUM


def _binary(op, a, b):
    if op in ("&&", "||", "^^", "==", "!=", "<", "<=", ">", ">="):
        return BOOL
    if op in ("&", "|", "^", "<<", ">>", "div"):
        return INT
    if op == "/":
        return NUM
    if op == "+":
        n = NUM | BOOL
        a, b = a & VALUES, b & VALUES
        if a == STR or b == STR:
            return STR
        if (a and a & ~n == 0) or (b and b & ~n == 0):
            return _arith(a, b) if a and b else 0
        if not a or not b:
            return 0
        return NUM | STR if (a & STR and b & STR) else _arith(a, b)
    return _arith(a, b)


_PROP_MASKS = {0: NUM, 1: INT, 2: STR, 3: BOOL, 5: OBJ | INT, 7: INT}


def _prop_mask(value, vartype):
    """Type of a Variable Definition. Expressions are assigned by generated code instead (see
    project.py), so they add their own type; the declared one stays for plain values."""
    if vartype in _PROP_MASKS:
        return _PROP_MASKS[vartype]
    if isinstance(value, bool):
        return BOOL
    if isinstance(value, (int, float)):
        return INT if float(value).is_integer() else NUM
    v = str(value or "").strip()
    if v.lower() in ("true", "false"):
        return BOOL
    if v[:1] in "\"'" and v:
        return STR
    try:
        return INT if float(v).is_integer() else NUM
    except ValueError:
        return 0 if vartype is not None else ANY


def _all_functions(units):
    for u in units:
        yield u.info
        for n in u.program.walk():
            if n.kind in ("FunctionDecl", "Function"):
                yield n.info


def infer(analysis):
    """Annotate every expression of the analysed project with `t` (a type mask). Returns the
    number of rounds the analysis took."""
    return _Infer(analysis).run()
