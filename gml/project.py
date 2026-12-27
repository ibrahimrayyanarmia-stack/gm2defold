"""GameMaker project model: every piece of GML code in a .yyp project, parsed.

    proj = load_project("path/to/MyGame")          # directory containing the .yyp
    for unit in proj.units():                      # events, scripts, room and instance code
        print(unit.label, len(unit.program.body))

Projects can also be built in memory (used by the tests):

    proj = Project.from_sources(
        objects={"objPlayer": {"parent": None, "events": {"Create_0": "hp = 3"}}},
        scripts={"scrUtil": "function add(a, b) { return a + b }"})
"""
import json
import os
import re

from .parser import parse, collect_macros

# ---------------------------------------------------------------------------------------------
# .yy files and event names (shared with gm2defold.py)


def load_yy(path):
    """Load a GameMaker .yy/.yyp file (JSON with trailing commas)."""
    with open(path, encoding="utf-8-sig") as f:
        s = f.read()
    s = re.sub(r",(\s*[}\]])", r"\1", s)
    return json.loads(s)


def read_gml(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        return f.read()


EVENT_NAMES = {
    (0, 0): "create", (1, 0): "destroy", (12, 0): "cleanup",
    (3, 0): "step", (3, 1): "step_begin", (3, 2): "step_end",
    (8, 0): "draw", (8, 64): "draw_gui", (8, 72): "draw_begin", (8, 73): "draw_end",
    (8, 74): "draw_gui_begin", (8, 75): "draw_gui_end", (8, 76): "draw_pre", (8, 77): "draw_post",
}
MOUSE_EVENTS = {0: "mouse_left_down", 1: "mouse_right_down", 2: "mouse_middle_down", 3: "mouse_no_button",
                4: "mouse_left_pressed", 5: "mouse_right_pressed", 6: "mouse_middle_pressed",
                7: "mouse_left_released", 8: "mouse_right_released", 9: "mouse_middle_released",
                10: "mouse_enter", 11: "mouse_leave",
                50: "global_left_down", 51: "global_right_down", 52: "global_middle_down",
                53: "global_left_pressed", 54: "global_right_pressed", 55: "global_middle_pressed",
                56: "global_left_released", 57: "global_right_released", 58: "global_middle_released",
                60: "mouse_wheel_up", 61: "mouse_wheel_down"}
OTHER_EVENTS = {0: "outside_room", 1: "intersect_boundary", 2: "game_start", 3: "game_end",
                4: "room_start", 5: "room_end", 7: "animation_end", 8: "animation_update", 9: "animation_event"}
for _i in range(16):
    OTHER_EVENTS[10 + _i] = "user%d" % _i
    OTHER_EVENTS[40 + _i] = "outside_view%d" % _i


def event_name_from_file(fname):
    """('step', 'Step_0') for 'Step_0.gml'; (('collision', 'objWall'), ...) for collision events;
    (None, base) when the file name isn't a known event."""
    base = fname[:-4] if fname.endswith(".gml") else fname
    m = re.match(r"^(Create|Destroy|CleanUp|Step|Draw|Alarm|Mouse|Other|Keyboard|KeyPress|KeyRelease|Collision)_(.+)$", base)
    if not m:
        return None, base
    kind, num = m.group(1), m.group(2)
    if kind == "Collision":
        return ("collision", num), base
    n = int(num) if num.isdigit() else None
    if kind == "Create": return "create", base
    if kind == "Destroy": return "destroy", base
    if kind == "CleanUp": return "cleanup", base
    if kind == "Step": return {0: "step", 1: "step_begin", 2: "step_end"}.get(n, base), base
    if kind == "Draw": return EVENT_NAMES.get((8, n), "draw_%s" % num), base
    if kind == "Alarm": return "alarm%d" % n, base
    if kind == "Mouse": return MOUSE_EVENTS.get(n, "mouse_%s" % num), base
    if kind == "Other": return OTHER_EVENTS.get(n, "other_%s" % num), base
    if kind == "Keyboard": return "key_down_%s" % num, base
    if kind == "KeyPress": return "key_pressed_%s" % num, base
    if kind == "KeyRelease": return "key_released_%s" % num, base
    return None, base


# Event name of the generated function that evaluates expression-valued Variable Definitions.
DEFINITIONS = "definitions"

# ---------------------------------------------------------------------------------------------
# Model

# Resource folder in the .yyp -> asset kind.
ASSET_KINDS = {
    "sprites": "sprite", "sounds": "sound", "objects": "object", "rooms": "room", "fonts": "font",
    "paths": "path", "scripts": "script", "shaders": "shader", "timelines": "timeline",
    "tilesets": "tileset", "sequences": "sequence", "animcurves": "animcurve",
    "extensions": "extension", "particles": "particle_system", "notes": "note",
}


# Asset kinds that the runtime refers to by their name string.
_NAMED_ASSETS = {"sprite", "sound", "room", "font", "path", "shader", "tileset", "sequence",
                 "timeline", "animcurve", "particle_system"}
_COLOUR = re.compile(r"^(\$[0-9A-Fa-f]+|#[0-9A-Fa-f]{6}|\d+)$")


def definition_source(vartype, value, assets):
    """GML expression for the value of a Variable Definition that has to be evaluated by code
    (`noone`, `INGR.PATTY`, a room instance, an object, ...). None when the plain value that the
    converter writes to meta.lua is right as it is."""
    s = str("" if value is None else value).strip()
    if vartype in (2, 3):               # string, boolean
        return None
    if vartype == 5 and not s:          # asset: nothing selected
        return "noone"
    if not s:
        return None
    if vartype == 5 and assets.get(s) in _NAMED_ASSETS:
        return None
    if vartype == 7 and _COLOUR.match(s):
        return None
    if vartype != 5:
        if s.lower() in ("true", "false") or re.match(r'^"[^"\\]*"$', s):
            return None
        try:
            float(s)
            return None
        except ValueError:
            pass
    return s


class CodeUnit:
    """One GML source: an object event, a script, room creation code or instance creation code.
    Variable Definitions whose value is an expression also become a unit, with one assignment per
    variable and event DEFINITIONS (kind "event" for the object's own, "instance" for the values
    set on a room instance).

    kind     "event" | "script" | "room" | "instance"
    name     event file base ("Step_0"), script name, room name or instance name
    obj      owning object (events and instance creation code), else None
    event    runtime event name ("step", "alarm0", ("collision", "objWall")), events only
    room     room name (room and instance creation code)
    path     source file (relative to the project root when loaded from disk)
    program  parsed AST (gml.ast Program)
    """

    def __init__(self, kind, name, source, path=None, obj=None, event=None, room=None):
        self.kind, self.name, self.source, self.path = kind, name, source, path
        self.obj, self.event, self.room = obj, event, room
        self.program = None

    @property
    def label(self):
        if self.kind == "event":
            return "%s/%s" % (self.obj, self.name)
        if self.kind == "instance":
            return "%s (%s in %s)" % (self.name, self.obj, self.room)
        if self.kind == "room":
            return "%s (room creation code)" % self.name
        return self.name

    @property
    def where(self):
        """File name used in diagnostics."""
        return self.path or self.label

    def __repr__(self):
        return "<CodeUnit %s %s>" % (self.kind, self.label)


class GMObject:
    def __init__(self, name, parent=None, sprite=None, props=None, prop_types=None, overrides=None):
        self.name, self.parent, self.sprite = name, parent, sprite
        self.props = dict(props or {})      # Variable Definitions: name -> raw value
        self.prop_types = dict(prop_types or {})    # name -> GameMaker varType (0 real, 1 int,
                                                    # 2 string, 3 bool, 4 expression, 5 asset, 7 colour)
        self.overrides = dict(overrides or {})      # parent's definitions changed by this object
        self.events = []                    # [CodeUnit]
        self.definitions = None             # CodeUnit | None

    def __repr__(self):
        return "<GMObject %s>" % self.name


class Project:
    def __init__(self, name="project", root=None):
        self.name, self.root = name, root
        self.objects = {}           # name -> GMObject
        self.scripts = {}           # name -> CodeUnit
        self.room_code = []         # [CodeUnit] kind "room"
        self.instance_code = []     # [CodeUnit] kind "instance"
        self.instance_definitions = []      # [CodeUnit] kind "instance", event DEFINITIONS
        self.assets = {}            # name -> kind ("sprite", "object", ...)
        self.room_order = []
        self.macros = {}

    def units(self):
        for o in self.objects.values():
            if o.definitions is not None:
                yield o.definitions
            yield from o.events
        yield from self.instance_definitions
        yield from self.scripts.values()
        yield from self.room_code
        yield from self.instance_code

    def ancestors(self, obj):
        """obj, its parent, grandparent, ... (stops at cycles and unknown objects)."""
        seen = []
        while obj in self.objects and obj not in seen:
            seen.append(obj)
            obj = self.objects[obj].parent
        return seen

    def prop_type(self, obj, name):
        """Declared type of a Variable Definition, looked up through the parents."""
        for o in self.ancestors(obj):
            if name in self.objects[o].prop_types:
                return self.objects[o].prop_types[name]
        return None

    def _definitions(self, obj, values):
        lines = []
        for name, value in values.items():
            src = definition_source(self.prop_type(obj, name), value, self.assets)
            if src is not None and self.prop_type(obj, name) is not None:
                lines.append("%s = %s;" % (name, src))
        return "\n".join(lines)

    def add_definitions(self, instance_props=()):
        """Create the DEFINITIONS units. instance_props: [(instance, object, room, {name: value})]."""
        for o in self.objects.values():
            src = self._definitions(o.name, dict(o.props, **o.overrides))
            if src:
                o.definitions = CodeUnit("event", "Variable Definitions", src,
                                         "objects/%s/%s.yy" % (o.name, o.name), obj=o.name, event=DEFINITIONS)
        for inst, obj, room, props in instance_props:
            src = self._definitions(obj, props)
            if src:
                self.instance_definitions.append(CodeUnit(
                    "instance", inst, src, "rooms/%s/%s.yy" % (room, room), obj=obj, event=DEFINITIONS, room=room))

    def parse_all(self):
        """Collect macros project-wide, then parse every unit."""
        self.macros = {}
        units = list(self.units())
        for u in units:
            self.macros.update(collect_macros(u.source))
        for u in units:
            u.program = parse(u.source, filename=u.where, macros=self.macros)
        return self

    def errors(self):
        for u in self.units():
            yield from u.program.errors

    # -- in-memory construction (tests) ---------------------------------------------------------
    @classmethod
    def from_sources(cls, objects=None, scripts=None, rooms=None, assets=None, name="test"):
        """objects: {name: {"parent": str, "props": {..}, "prop_types": {..}, "events": {"Step_0": src}}};
        scripts: {name: src}; rooms: {name: {"code": src, "instances": {inst: (obj, src)}}};
        assets: {name: kind}."""
        p = cls(name)
        for oname, d in (objects or {}).items():
            o = GMObject(oname, d.get("parent"), d.get("sprite"), d.get("props"), d.get("prop_types"))
            for base, src in d.get("events", {}).items():
                ev, base = event_name_from_file(base + ".gml")
                o.events.append(CodeUnit("event", base, src, "objects/%s/%s.gml" % (oname, base),
                                         obj=oname, event=ev))
            p.objects[oname] = o
            p.assets[oname] = "object"
        for sname, src in (scripts or {}).items():
            p.scripts[sname] = CodeUnit("script", sname, src, "scripts/%s/%s.gml" % (sname, sname))
            p.assets[sname] = "script"
        for rname, d in (rooms or {}).items():
            p.assets[rname] = "room"
            p.room_order.append(rname)
            if d.get("code"):
                p.room_code.append(CodeUnit("room", rname, d["code"],
                                            "rooms/%s/RoomCreationCode.gml" % rname, room=rname))
            for iname, (obj, src) in d.get("instances", {}).items():
                p.instance_code.append(CodeUnit(
                    "instance", iname, src, "rooms/%s/InstanceCreationCode_%s.gml" % (rname, iname),
                    obj=obj, room=rname))
        for aname, kind in (assets or {}).items():
            p.assets.setdefault(aname, kind)
        p.add_definitions()
        return p.parse_all()


def find_yyp(src):
    yyps = sorted(f for f in os.listdir(src) if f.endswith(".yyp"))
    return os.path.join(src, yyps[0]) if yyps else None


def load_project(src):
    """Load and parse every GML source of the GameMaker project in directory `src`."""
    yyp_path = find_yyp(src)
    if not yyp_path:
        raise FileNotFoundError("no .yyp in " + src)
    yyp = load_yy(yyp_path)
    p = Project(yyp.get("name") or os.path.basename(yyp_path)[:-4], src)
    instance_names, instance_props = [], []
    res = [r["id"]["path"] for r in yyp.get("resources", [])]

    def rel(*parts):
        return os.path.join(*parts).replace("\\", "/")

    for path in sorted(res):
        folder = path.split("/", 1)[0]
        kind = ASSET_KINDS.get(folder)
        full = os.path.join(src, path)
        if kind is None or kind == "note" or not os.path.exists(full):
            continue
        name = os.path.splitext(os.path.basename(path))[0]
        p.assets[name] = kind
        d = os.path.dirname(full)
        if kind == "object":
            y = load_yy(full)
            name = y.get("name", name)
            o = GMObject(name, (y.get("parentObjectId") or {}).get("name"),
                         (y.get("spriteId") or {}).get("name"),
                         {pr["name"]: pr.get("value") for pr in y.get("properties", [])},
                         {pr["name"]: pr.get("varType", 0) for pr in y.get("properties", [])},
                         {pr["propertyId"]["name"]: pr.get("value") for pr in y.get("overriddenProperties", [])})
            for f in sorted(os.listdir(d)):
                if f.endswith(".gml"):
                    ev, base = event_name_from_file(f)
                    o.events.append(CodeUnit("event", base, read_gml(os.path.join(d, f)),
                                             rel(os.path.dirname(path), f), obj=name, event=ev))
            p.objects[name] = o
        elif kind == "script":
            g = os.path.join(d, name + ".gml")
            src_ = read_gml(g) if os.path.exists(g) else ""
            p.scripts[name] = CodeUnit("script", name, src_, rel(os.path.dirname(path), name + ".gml"))
        elif kind == "room":
            y = load_yy(full)
            name = y.get("name", name)
            cc = os.path.join(d, "RoomCreationCode.gml")
            if os.path.exists(cc):
                p.room_code.append(CodeUnit("room", name, read_gml(cc),
                                            rel(os.path.dirname(path), "RoomCreationCode.gml"), room=name))
            for inst in _room_instances(y.get("layers", [])):
                instance_names.append(inst["name"])
                props = {pr["propertyId"]["name"]: pr.get("value") for pr in inst.get("properties", []) or []}
                if props:
                    instance_props.append((inst["name"], inst["objectId"]["name"], name, props))
                if not inst.get("hasCreationCode"):
                    continue
                f = "InstanceCreationCode_%s.gml" % inst["name"]
                if os.path.exists(os.path.join(d, f)):
                    p.instance_code.append(CodeUnit(
                        "instance", inst["name"], read_gml(os.path.join(d, f)),
                        rel(os.path.dirname(path), f), obj=inst["objectId"]["name"], room=name))

    order = [n["roomId"]["name"] for n in yyp.get("RoomOrderNodes", [])]
    p.room_order = [r for r in order if p.assets.get(r) == "room"]
    for n in instance_names:            # instance names are constants in GML
        p.assets.setdefault(n, "instance")
    p.add_definitions(instance_props)
    return p.parse_all()


def _room_instances(layers):
    for L in layers:
        yield from L.get("instances", []) or []
        yield from _room_instances(L.get("layers", []) or [])
