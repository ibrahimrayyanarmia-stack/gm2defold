"""What the semantic pass knows about GameMaker built-ins, the gm2defold runtime and Lua names.

    rt = load_runtime()                 # scans template/gm/*.lua once
    rt.has("draw_sprite")               # GML name provided by the runtime
    rt.uses_current("place_meeting")    # runtime function that acts on gm.current (implicit self)

The runtime is scanned statically (no Lua interpreter needed): top-level `function name(`,
`export("name", ...)`, top-level assignments `a, b = ...` and `G.name = ...`. Names that the runtime
sets at run time (`mouse_x`, `room`, ...) are listed in RUNTIME_DYNAMIC.
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RUNTIME_DIR = os.path.join(os.path.dirname(HERE), "template", "gm")

# ---------------------------------------------------------------------------------------------
# GameMaker built-in variables

# Built-in instance variables (`x` in an event is `self.x`).
INSTANCE_VARS = set("""
x y xprevious yprevious xstart ystart hspeed vspeed direction speed friction gravity
gravity_direction object_index id solid persistent mask_index alarm visible sprite_index
sprite_width sprite_height sprite_xoffset sprite_yoffset image_number image_index image_speed
depth image_xscale image_yscale image_angle image_alpha image_blend bbox_left bbox_right bbox_top
bbox_bottom layer path_index path_position path_positionprevious path_speed path_scale
path_orientation path_endaction timeline_index timeline_position timeline_speed timeline_running
timeline_loop in_sequence sequence_instance drawn_by_sequence on_ui_layer managed
phy_active phy_angular_velocity phy_angular_damping phy_linear_velocity_x phy_linear_velocity_y
phy_linear_damping phy_speed_x phy_speed_y phy_speed phy_position_x phy_position_y
phy_position_xprevious phy_position_yprevious phy_rotation phy_fixed_rotation phy_bullet
phy_mass phy_inertia phy_com_x phy_com_y phy_dynamic phy_kinematic phy_sleeping
phy_collision_points phy_collision_x phy_collision_y phy_col_normal_x phy_col_normal_y
""".split())

# The subset the runtime implements (fields set by new_instance plus computed getters).
RUNTIME_INSTANCE_VARS = set("""
x y xprevious yprevious xstart ystart hspeed vspeed direction speed friction gravity
gravity_direction object_index id solid persistent mask_index alarm visible sprite_index
sprite_width sprite_height sprite_xoffset sprite_yoffset image_number image_index image_speed
depth image_xscale image_yscale image_angle image_alpha image_blend bbox_left bbox_right bbox_top
bbox_bottom layer
""".split())

# Built-in global variables (read bare, not through self).
GLOBAL_VARS = set("""
room room_first room_last room_width room_height room_persistent room_speed room_caption
score lives health show_score show_lives show_health caption_score caption_lives caption_health
mouse_x mouse_y mouse_button mouse_lastbutton keyboard_key keyboard_lastkey keyboard_lastchar
keyboard_string cursor_sprite current_time current_year current_month current_day
current_weekday current_hour current_minute current_second delta_time fps fps_real
instance_count instance_id view_enabled view_visible view_xport view_yport view_wport view_hport
view_camera view_current application_surface os_type os_device os_browser os_version
browser_width browser_height display_aa async_load event_type event_number event_object
event_action debug_mode game_id game_display_name game_project_name game_save_id
working_directory temp_directory program_directory background_colour background_color
background_showcolour webgl_enabled font_texture_page_size secure_mode error_last
error_occurred iap_data rollback_current_frame rollback_confirmed_frame rollback_event_id
rollback_event_param rollback_game_running rollback_api_server
""".split())

# Names that refer to the function's arguments in old-style scripts.
ARGUMENT_VARS = {"argument", "argument_count"} | {"argument%d" % i for i in range(16)}

# Identifiers with a fixed meaning.
KEYWORD_IDENTS = {"self", "other", "global", "all", "noone"}

# Prefixes of GameMaker built-in constants (`c_white`, `vk_left`, `ev_step`, ...). A name with one
# of these prefixes that the project never assigns is taken to be a built-in constant.
CONSTANT_PREFIXES = tuple("""
c_ vk_ mb_ fa_ bm_ ev_ ef_ pt_ ps_ ty_ ds_type_ buffer_ os_ browser_ device_ display_ tm_ gp_
audio_falloff_ cr_ lb_ kbv_ matrix_ pr_ tf_ cmpfunc_ cull_ gamespeed_ layerelementtype_
seqtracktype_ seqplay_ seqdir_ seqtextkey_ animcurvetype_ asset_ spritespeed_ bboxmode_ bboxkind_
network_ phy_joint_ phy_debug_ achievement_ leaderboard_ ov_ timezone_ video_ vertex_
texturegroup_ mip_ path_action_ iap_ lighttype_ time_source_ nineslice_
""".split())

# Other built-in constants without a common prefix.
CONSTANTS = set("""
audio_mono audio_stereo audio_3d pi NaN infinity pointer_null pointer_invalid GM_build_date GM_version GM_runtime_version
GM_project_filename GM_build_type GM_is_sandboxed text_type
""".split())

# ---------------------------------------------------------------------------------------------
# Runtime

# Runtime globals that are Lua-side helpers, not GML names. A GML local or user function with one of
# these names must be renamed so it doesn't shadow or replace the helper.
RUNTIME_HELPERS = {"arr", "current_time_ms", "first", "inherited", "ipairs0", "num", "str",
                   "truthy", "with_", "gm"}

# GML names the runtime provides under another Lua name (Lua's `string` is the string library).
RUNTIME_ALIASES = {"string": "str"}

# Globals the runtime sets at run time (not visible to the static scan).
RUNTIME_DYNAMIC = ({"mouse_x", "mouse_y", "room", "current_time", "delta_time", "fps", "fps_real",
                    "current_year", "current_month", "current_day", "current_weekday",
                    "current_hour", "current_minute", "current_second"}
                   | {"vk_numpad%d" % i for i in range(10)} | {"vk_f%d" % i for i in range(1, 13)})

# ---------------------------------------------------------------------------------------------
# Lua

LUA_KEYWORDS = set("and break do else elseif end false for function goto if in local nil not or "
                   "repeat return then true until while".split())

# Globals of Lua 5.1 / LuaJIT and of the Defold engine. A user script function or asset with one
# of these names would replace them.
LUA_GLOBALS = set("""
_G _VERSION assert collectgarbage dofile error getfenv getmetatable ipairs load loadfile
loadstring module next pairs pcall print rawequal rawget rawset require select setfenv
setmetatable tonumber tostring type unpack xpcall coroutine debug io math os package string table
bit jit
b2d bit buffer camera collectionfactory collectionproxy crash factory font go graphics gui hash
hash_to_hex html5 http image json label liveupdate model msg particlefx physics pprint profiler
render resource socket sound sprite sys tilemap timer vmath window zlib
""".split())

# Names the code generator emits on its own inside a function. A GML local with one of these
# names is renamed so the generated helper calls keep working.
CODEGEN_RESERVED = LUA_GLOBALS | RUNTIME_HELPERS | {
    "self", "other", "global", "noone", "all", "static", "argument", "argument_count",
    "array_set", "floor", "method", "room_goto"}


class Runtime:
    """Globals exported by the gm2defold runtime (template/gm/*.lua)."""

    def __init__(self, names=(), current_users=(), source="(none)", functions=()):
        self.names = set(names) | RUNTIME_DYNAMIC
        self.functions = set(functions)
        self.current_users = set(current_users)
        self.source = source

    def has(self, name):
        """True if `name` is a GML function or constant the runtime provides."""
        if name in RUNTIME_ALIASES:
            return RUNTIME_ALIASES[name] in self.names
        return name in self.names and name not in RUNTIME_HELPERS

    def is_function(self, name):
        return self.lua_name(name) in self.functions

    def lua_name(self, name):
        """The Lua global that implements GML `name` (`string` -> `str`)."""
        return RUNTIME_ALIASES.get(name, name)

    def uses_current(self, name):
        """True if the runtime function acts on gm.current (GML's implicit self)."""
        return name in self.current_users

    def gml_names(self):
        return (self.names - RUNTIME_HELPERS) | {k for k, v in RUNTIME_ALIASES.items() if v in self.names}


_TOP_FUNC = re.compile(r"^function ([A-Za-z_]\w*)\s*\(")
_EXPORT = re.compile(r"""^\s*export\(\s*["']([A-Za-z_]\w*)["']""")
_TOP_ASSIGN = re.compile(r"^([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*=(?!=)")
_G_FIELD = re.compile(r"\bG\.([A-Za-z_]\w*)\s*(?=,|=(?!=))")


_IMPLICIT_SELF_PARAM = re.compile(r"^function [A-Za-z_]\w*\s*\([^)]*\bself\b")
_WORD = re.compile(r"[A-Za-z_]\w*")


def scan_runtime_source(src):
    """(names, bodies) of one runtime Lua file: every global it defines, and the source lines of
    each top-level function (used to find the functions that act on gm.current)."""
    names, bodies = set(), {}
    current = None
    for line in src.splitlines():
        m = _TOP_FUNC.match(line)
        if m:
            current = m.group(1)
            names.add(current)
        elif line.startswith(("local ", "function ", "export(")) or _TOP_ASSIGN.match(line):
            current = None
        m = _EXPORT.match(line)
        if m:
            names.add(m.group(1))
            current = m.group(1)
        m = _TOP_ASSIGN.match(line)
        if m:
            names.update(n.strip() for n in m.group(1).split(","))
        names.update(_G_FIELD.findall(line))
        if current:
            bodies.setdefault(current, []).append(line)
    return names, bodies


def _current_users(bodies):
    """Functions that use gm.current, directly, through an optional trailing `self` parameter
    (`function place_meeting(x, y, obj, self)`), or by calling such a function."""
    # Target dispatch helpers only read gm.current to resolve `self`/`other` targets; following
    # them would mark every instance_* lookup as acting on the current instance.
    skip = {"each", "first", "with_", "inherited", "method", "script_execute"}
    users = set()
    calls = {}
    for name, lines in bodies.items():
        if name in skip:
            continue
        text = "\n".join(lines)
        if "gm.current" in text or _IMPLICIT_SELF_PARAM.match(lines[0]):
            users.add(name)
        calls[name] = (set(_WORD.findall(text)) & set(bodies)) - skip
    changed = True
    while changed:
        changed = False
        for name, callees in calls.items():
            if name not in users and callees & users:
                users.add(name)
                changed = True
    return users


_cache = {}


def load_runtime(path=None):
    """Scan the runtime directory (default: gm2defold/template/gm). Cached per path."""
    path = os.path.abspath(path or DEFAULT_RUNTIME_DIR)
    if path in _cache:
        return _cache[path]
    names, bodies = set(), {}
    if os.path.isdir(path):
        for f in sorted(os.listdir(path)):
            if f.endswith(".lua"):
                with open(os.path.join(path, f), encoding="utf-8", errors="replace") as fh:
                    n, b = scan_runtime_source(fh.read())
                names |= n
                bodies.update(b)
    rt = Runtime(names, _current_users(bodies), path, functions=bodies)
    _cache[path] = rt
    return rt


def is_constant_name(name):
    return name in CONSTANTS or name.startswith(CONSTANT_PREFIXES)


def lua_safe(name, reserved=CODEGEN_RESERVED):
    """A Lua identifier for a GML name: Lua keywords and reserved names get a `_` suffix."""
    while name in LUA_KEYWORDS or name in reserved:
        name += "_"
    return name
