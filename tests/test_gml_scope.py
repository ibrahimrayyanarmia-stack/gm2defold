import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gml.project import Project, load_project, event_name_from_file  # noqa: E402
from gml.scope import analyze  # noqa: E402
from gml import builtins as B  # noqa: E402


def project(**kw):
    kw.setdefault("assets", {})
    kw["assets"].setdefault("sprPlayer", "sprite")
    kw["assets"].setdefault("sndJump", "sound")
    return Project.from_sources(**kw)


def syms(unit, name):
    """Symbols of every Ident `name` in a unit, in source order."""
    return [n.sym for n in unit.program.walk() if n.kind == "Ident" and n.name == name]


def kinds(unit, name):
    return [s.kind for s in syms(unit, name)]


def event(p, obj, ev="Create_0"):
    return next(u for u in p.objects[obj].events if u.name == ev)


def codes(a, code):
    return [d for d in a.diagnostics if d.code == code]


class EventScope(unittest.TestCase):
    def setUp(self):
        self.p = project(objects={
            "objPlayer": {"props": {"maxHp": 3}, "events": {
                "Create_0": "hp = maxHp; spd = 2; sprite_index = sprPlayer;",
                "Step_0": "var dx = keyboard_check(vk_right) - keyboard_check(vk_left);\n"
                          "x += dx * spd; if (hp <= 0) instance_destroy(); audio_play_sound(sndJump, 1, false)",
            }},
            "objEnemy": {"events": {"Collision_objPlayer": "other.hp -= 1; x = other.x"}},
        })
        self.a = analyze(self.p)

    def test_instance_variables(self):
        step = event(self.p, "objPlayer", "Step_0")
        self.assertEqual(kinds(step, "spd"), ["self"])
        self.assertEqual(kinds(step, "hp"), ["self"])
        self.assertEqual(kinds(event(self.p, "objPlayer"), "maxHp"), ["self"])   # Variable Definition

    def test_locals_builtins_runtime_assets(self):
        step = event(self.p, "objPlayer", "Step_0")
        self.assertEqual(kinds(step, "dx"), ["local"])
        decl = next(n for n in step.program.walk() if n.kind == "VarDecl")
        self.assertEqual(decl.lua, "dx")
        self.assertEqual(kinds(step, "x"), ["builtin"])
        self.assertEqual(kinds(step, "keyboard_check"), ["runtime", "runtime"])
        self.assertEqual(kinds(step, "vk_right"), ["runtime"])
        self.assertEqual(kinds(step, "sndJump"), ["asset"])
        self.assertEqual(syms(step, "sndJump")[0].asset_kind, "sound")
        self.assertTrue(syms(step, "x")[0].write)

    def test_collision_other(self):
        col = event(self.p, "objEnemy", "Collision_objPlayer")
        self.assertEqual(kinds(col, "other"), ["keyword", "keyword"])
        accesses = [n.access for n in col.program.walk() if n.kind == "Member"]
        self.assertEqual(accesses, ["other", "other"])

    def test_object_vars(self):
        self.assertTrue({"hp", "spd", "maxHp"} <= self.a.object_variables("objPlayer"))
        self.assertEqual(self.a.diagnostics, [])


class LocalOrder(unittest.TestCase):
    def test_var_scope_starts_at_declaration(self):
        p = project(objects={"o": {"events": {"Create_0": "n = 1; a = n; var n = 2; b = n"}}})
        analyze(p)
        self.assertEqual(kinds(event(p, "o"), "n"), ["self", "self", "local"])

    def test_locals_do_not_leak_into_functions(self):
        p = project(objects={"o": {"events": {"Create_0": "var k = 1; f = function() { return k; }"}}})
        a = analyze(p)
        self.assertEqual(kinds(event(p, "o"), "k"), ["unresolved"])
        self.assertEqual([d.name for d in codes(a, "unresolved")], ["k"])

    def test_for_and_catch_locals(self):
        p = project(objects={"o": {"events": {"Create_0":
            "for (var i = 0; i < 3; i++) total += i; try { t = 1 } catch (e) { show_debug_message(e) }"}}})
        analyze(p)
        u = event(p, "o")
        self.assertEqual(set(kinds(u, "i")), {"local"})
        self.assertEqual(kinds(u, "e"), ["local"])

    def test_lua_keyword_locals_renamed(self):
        p = project(objects={"o": {"events": {"Create_0": "var end = 1, next = 2; total = end + next"}}})
        a = analyze(p)
        u = event(p, "o")
        self.assertEqual([s.lua for s in syms(u, "end")], ["end_"])
        self.assertEqual([s.lua for s in syms(u, "next")], ["next_"])
        self.assertEqual(sorted(d.name for d in codes(a, "renamed")), ["end", "next"])
        self.assertEqual([n.lua for n in u.program.walk() if n.kind == "VarDecl"], ["end_", "next_"])


class ScriptFunctions(unittest.TestCase):
    SRC = """
        counter = 0                              // script level: global
        function add(a, b) { return a + b }
        function move_me(dx) { x += dx }
        function step_all() { move_me(1) }      // needs self through move_me
        function with_only() { with (objPlayer) { move_me(2); hp = 0 } }
        function use_other() { with (objPlayer) { other.hp = hp } }
        function make_cb() { return function() { return hp } }
        function collide() { return place_meeting(x, y, objPlayer) }
        function collide_only() { return instance_place(0, 0, objPlayer) }
        function caller_other() { return other.hp }
    """

    def setUp(self):
        self.p = project(scripts={"scrUtil": self.SRC},
                         objects={"objPlayer": {"events": {"Create_0": "hp = 1; step_all(); cb = add"}}})
        self.a = analyze(self.p)
        self.f = self.a.functions

    def test_script_level_is_global(self):
        self.assertEqual(kinds(self.p.scripts["scrUtil"], "counter"), ["global"])
        self.assertIn("counter", self.a.globals)

    def test_needs_self(self):
        want = {"add": False, "move_me": True, "step_all": True, "with_only": False, "use_other": True,
                "make_cb": True, "collide": True, "collide_only": False, "caller_other": False}
        self.assertEqual({k: f.needs_self for k, f in self.f.items()}, want)

    def test_flags(self):
        self.assertTrue(self.f["collide_only"].uses_current)
        self.assertFalse(self.f["collide_only"].uses_self)
        self.assertTrue(self.f["caller_other"].uses_other)
        self.assertTrue(self.f["add"].referenced)
        self.assertEqual(self.f["add"].params, ["a", "b"])
        self.assertEqual(self.f["add"].kind, "script")

    def test_calls_resolve_to_functions(self):
        u = event(self.p, "objPlayer")
        self.assertEqual(kinds(u, "step_all"), ["function"])
        self.assertIs(syms(u, "step_all")[0].info, self.f["step_all"])

    def test_renamed_functions(self):
        p = project(scripts={"s": "function print(t) { show_debug_message(t) }\n"
                                  "function str(v) { return v }\nfunction draw_self() { }"},
                    objects={"o": {"events": {"Create_0": "print(str(1))"}}})
        a = analyze(p)
        self.assertEqual({k: f.lua for k, f in a.functions.items()},
                         {"print": "print_", "str": "str_", "draw_self": "draw_self_"})
        self.assertEqual(syms(event(p, "o"), "print")[0].lua, "print_")


class Structs(unittest.TestCase):
    SRC = """
        function Vec(_x, _y) constructor {
            x = _x; y = _y;
            static count = 0;
            static len = function() { return sqrt(x * x + y * y) }
        }
        function Vec3(_x, _y, _z) : Vec(_x, _y) constructor { z = _z }
        function make() { return { a: 1, get: function() { return a } } }
    """

    def setUp(self):
        self.p = project(scripts={"scrVec": self.SRC},
                         objects={"o": {"events": {"Create_0": "v = new Vec3(1, 2, 3); n = new add()"}}})
        self.a = analyze(self.p)

    def test_constructor_fields(self):
        u = self.p.scripts["scrVec"]
        self.assertEqual(set(kinds(u, "x")), {"self"})     # struct field, not the builtin x
        self.assertEqual(kinds(u, "Vec"), ["function"])
        self.assertEqual(self.a.functions["Vec"].kind, "constructor")
        self.assertEqual(self.a.functions["Vec"].statics, {"count", "len"})

    def test_struct_literal_methods(self):
        self.assertEqual(kinds(self.p.scripts["scrVec"], "a"), ["self"])
        self.assertFalse(self.a.functions["make"].needs_self)

    def test_new_on_unknown(self):
        self.assertEqual([d.name for d in codes(self.a, "unsupported-function")], ["add"])


class EnumsAndMembers(unittest.TestCase):
    def setUp(self):
        self.p = project(
            scripts={"scrEnums": "enum STATE { idle, walk = 5, run, jump = STATE.walk * 2 }\n"
                                 "enum FLAG { a = 1 << 2, b }\nglobalvar score_total;\nscore_total = 0;"},
            objects={"objPlayer": {"events": {"Create_0":
                "state = STATE.run; f = FLAG.b; objEnemy.hp = 3; with (objEnemy) speed_mul = 2;"
                "t = objEnemy.hp; score_total += 1; global.level = 1; q = global.missing; z = STATE.nope"}},
                "objEnemy": {"events": {}}})
        self.a = analyze(self.p)

    def test_enum_values(self):
        self.assertEqual(self.a.enums, {"STATE": {"idle": 0, "walk": 5, "run": 6, "jump": 10},
                                        "FLAG": {"a": 4, "b": 5}})

    def test_member_access(self):
        u = event(self.p, "objPlayer")
        m = [(n.object.name if n.object.kind == "Ident" else "?", n.name, n.access, getattr(n, "const", None))
             for n in u.program.walk() if n.kind == "Member"]
        self.assertEqual(m, [("STATE", "run", "enum", 6), ("FLAG", "b", "enum", 5),
                             ("objEnemy", "hp", "object", None), ("objEnemy", "hp", "object", None),
                             ("global", "level", "global", None), ("global", "missing", "global", None),
                             ("STATE", "nope", "enum", None)])

    def test_object_vars_from_member_and_with(self):
        self.assertTrue({"hp", "speed_mul"} <= self.a.object_variables("objEnemy"))
        w = next(n for n in event(self.p, "objPlayer").program.walk() if n.kind == "With")
        self.assertEqual(w.target_object, "objEnemy")

    def test_globalvar(self):
        self.assertEqual(kinds(event(self.p, "objPlayer"), "score_total"), ["global"])

    def test_diagnostics(self):
        self.assertEqual([d.name for d in codes(self.a, "unknown-enum-member")], ["STATE.nope"])
        self.assertEqual([d.name for d in codes(self.a, "unassigned-global")], ["global.missing"])


class Diagnostics(unittest.TestCase):
    def test_unsupported_and_unresolved(self):
        p = project(objects={"o": {"events": {"Step_0":
            "a = 1\nb = path_index\nc = os_unknown_thing\nd = never_set\nfoo_bar(1)\ne = string(a)"}}})
        a = analyze(p)
        got = sorted((d.code, d.name, d.line) for d in a.diagnostics)
        self.assertEqual(got, [("unresolved", "never_set", 4),
                               ("unsupported-constant", "os_unknown_thing", 3),
                               ("unsupported-function", "foo_bar", 5),
                               ("unsupported-variable", "path_index", 2)])
        self.assertEqual(syms(event(p, "o", "Step_0"), "string")[0].lua, "str")
        self.assertTrue(all(d.file == "objects/o/Step_0.gml" for d in a.diagnostics))

    def test_method_variables_are_not_unsupported(self):
        p = project(objects={"o": {"events": {"Create_0": "function hop() { y -= 1 }\ncb = function() {}",
                                              "Step_0": "hop(); cb()"}}})
        a = analyze(p)
        self.assertEqual(a.diagnostics, [])
        self.assertEqual(kinds(event(p, "o", "Step_0"), "hop"), ["self"])

    def test_name_clash(self):
        p = project(assets={"sprite": "sprite", "draw_text": "sound"})
        a = analyze(p)
        self.assertEqual(sorted((d.severity, d.name) for d in codes(a, "name-clash")),
                         [("error", "sprite"), ("warning", "draw_text")])

    def test_parse_errors_are_reported(self):
        p = project(objects={"o": {"events": {"Create_0": "a = ;\nb = 2"}}})
        a = analyze(p)
        self.assertEqual([(d.code, d.line) for d in a.diagnostics], [("parse-error", 1)])

    def test_room_and_instance_code(self):
        p = project(objects={"o": {"events": {"Create_0": "hp = 1"}}},
                    rooms={"rm": {"code": "global.started = true", "instances": {"inst_1": ("o", "hp = 5")}}})
        a = analyze(p)
        inst = p.instance_code[0]
        self.assertEqual(kinds(inst, "hp"), ["self"])
        self.assertEqual(inst.info.kind, "instance")
        self.assertIn("started", a.globals)


class Runtime(unittest.TestCase):
    def test_scan(self):
        src = ('function draw_it(a) return a end\nexport("sqr", function(x) return x * x end)\n'
               'c_one, c_two = 1, 2\nG.alias_name = G.draw_it\nlocal function hidden() end\n'
               'function near(x, y, self)\n\tself = self or gm.current\nend\n'
               'function near_any(x) return near(x, 0) end\n')
        names, bodies = B.scan_runtime_source(src)
        self.assertEqual(names, {"draw_it", "sqr", "c_one", "c_two", "alias_name", "near", "near_any"})
        self.assertEqual(B._current_users(bodies), {"near", "near_any"})

    def test_template_runtime(self):
        rt = B.load_runtime()
        for name in ("draw_sprite", "instance_create_depth", "c_white", "mouse_x", "vk_f5", "string"):
            self.assertTrue(rt.has(name), name)
        for name in ("str", "first", "with_", "truthy"):
            self.assertFalse(rt.has(name), name)     # Lua-side helpers, not GML names
        self.assertTrue(rt.uses_current("place_meeting"))
        self.assertFalse(rt.uses_current("instance_find"))


class Loader(unittest.TestCase):
    def test_load_project(self):
        with tempfile.TemporaryDirectory() as d:
            def write(rel, text):
                path = os.path.join(d, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write(text)
            write("Game.yyp", json.dumps({"name": "Game", "resources": [
                {"id": {"name": "objA", "path": "objects/objA/objA.yy"}},
                {"id": {"name": "scrB", "path": "scripts/scrB/scrB.yy"}},
                {"id": {"name": "rmMain", "path": "rooms/rmMain/rmMain.yy"}},
                {"id": {"name": "sprA", "path": "sprites/sprA/sprA.yy"}},
            ], "RoomOrderNodes": [{"roomId": {"name": "rmMain"}}]}) + "\n")
            write("objects/objA/objA.yy", '{"name": "objA", "parentObjectId": null, "properties": '
                  '[{"name": "speedMul", "value": "1",},],}')
            write("objects/objA/Create_0.gml", "hp = speedMul")
            write("objects/objA/Alarm_3.gml", "hp -= 1")
            write("scripts/scrB/scrB.yy", "{}")
            write("scripts/scrB/scrB.gml", "#macro TOP 10\nfunction top() { return TOP }")
            write("rooms/rmMain/rmMain.yy", json.dumps({"name": "rmMain", "layers": [{"instances": [
                {"name": "inst_1", "hasCreationCode": True, "objectId": {"name": "objA"}}]}]}))
            write("rooms/rmMain/RoomCreationCode.gml", "global.lvl = 1")
            write("rooms/rmMain/InstanceCreationCode_inst_1.gml", "hp = 2")
            write("sprites/sprA/sprA.yy", "{}")
            p = load_project(d)
        self.assertEqual(p.name, "Game")
        self.assertEqual(p.assets, {"objA": "object", "scrB": "script", "rmMain": "room", "sprA": "sprite",
                                        "inst_1": "instance"})
        self.assertEqual([(u.kind, u.label, u.event) for u in p.units()],
                         [("event", "objA/Alarm_3", "alarm3"), ("event", "objA/Create_0", "create"),
                          ("script", "scrB", None), ("room", "rmMain (room creation code)", None),
                          ("instance", "inst_1 (objA in rmMain)", None)])
        self.assertEqual(p.objects["objA"].props, {"speedMul": "1"})
        self.assertEqual(p.room_order, ["rmMain"])
        self.assertIn("TOP", p.macros)
        self.assertEqual(list(p.errors()), [])
        a = analyze(p)
        self.assertEqual(a.diagnostics, [])

    def test_event_names(self):
        self.assertEqual(event_name_from_file("Step_2.gml"), ("step_end", "Step_2"))
        self.assertEqual(event_name_from_file("Collision_objWall.gml"), (("collision", "objWall"), "Collision_objWall"))
        self.assertEqual(event_name_from_file("Other_12.gml")[0], "user2")
        self.assertEqual(event_name_from_file("Draw_64.gml")[0], "draw_gui")


if __name__ == "__main__":
    unittest.main()
