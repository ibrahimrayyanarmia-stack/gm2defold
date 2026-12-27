import os
import re
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gml import Generator, analyze  # noqa: E402
from gml.project import Project  # noqa: E402


def luajit():
    """LUAJIT, engine/luajit-64.exe, or luajit / lua5.1 on the PATH."""
    for p in (os.environ.get("LUAJIT"), os.path.join(ROOT, "engine", "luajit-64.exe")):
        if p and os.path.exists(p):
            return p
    return shutil.which("luajit") or shutil.which("lua5.1")


def generate(**kw):
    kw.setdefault("assets", {}).setdefault("sprPlayer", "sprite")
    gen = Generator(analyze(Project.from_sources(**kw)))
    return gen, {u.where: gen.unit(u) for u in gen.analysis.project.units()}


def event(src, ev="Step_0", **obj):
    """Lua lines of the body of one event of objA; objB is another object with a variable hp."""
    objects = {"objA": dict(obj, events={ev: src}), "objB": {"events": {"Create_0": "hp = 1; list = [1, 2];"}}}
    _, out = generate(objects=objects)
    lines = out["objects/objA/%s.gml" % ev].strip().split("\n")
    return "\n".join(l[1:] for l in lines[1:-1])


class Text(unittest.TestCase):
    """GML in, expected Lua out."""

    def check(self, gml, lua, **kw):
        self.assertEqual(event(gml, **kw), lua)

    def test_instance_and_local_variables(self):
        self.check("var a = 1; b = a; a += 2; x -= a",
                   "local a = 1\nself.b = a\na = a + 2\nself.x = self.x - a")

    def test_event_header(self):
        _, out = generate(objects={"objA": {"events": {"Step_0": "x = 1", "Collision_objB": "other.hp = 0"}},
                                   "objB": {"events": {"Create_0": "hp = 1"}}})
        self.assertEqual(out["objects/objA/Step_0.gml"], "function O.step(self)\n\tself.x = 1\nend")
        self.assertIn("function(self, other)\n\tother.hp = 0\nend", out["objects/objA/Collision_objB.gml"])

    def test_conditions(self):
        self.check("n = 1; if n x = 0; if (!n) x = 1; if (n > 1 && !keyboard_check(vk_left)) x = 2",
                   "self.n = 1\nif truthy(self.n) then\n\tself.x = 0\nend\n"
                   "if not truthy(self.n) then\n\tself.x = 1\nend\n"
                   "if self.n > 1 and not keyboard_check(vk_left) then\n\tself.x = 2\nend")

    def test_booleans_in_arithmetic(self):
        self.check("x += keyboard_check(vk_right) - keyboard_check(vk_left)",
                   "self.x = self.x + (num(keyboard_check(vk_right)) - num(keyboard_check(vk_left)))")

    def test_plus(self):
        self.check('s = "a" + string(1); t = 1 + 2 * x', 's'.join(["self.", ' = "a" .. str(1)\nself.t = 1 + 2 * self.x']))

    def test_object_names(self):
        self.check("if (instance_exists(objB)) { objB.hp = objB.hp - 1; }",
                   'if instance_exists(objB) then\n\tgm.set(objB, "hp", first(objB).hp - 1)\nend')

    def test_with(self):
        self.check("with (objB) { hp = other.x; if (hp > 3) break; }",
                   "with_(objB, function(o)\n\to.hp = self.x\n\tif o.hp > 3 then\n\t\treturn false\n\tend\nend)")

    def test_for(self):
        self.check("for (var i = 0; i < 3; i++) x += i", "for i = 0, 2 do\n\tself.x = self.x + i\nend")
        # the limit changes inside the loop
        self.assertIn("while", event("n = 3; for (var i = 0; i < n; i++) n--"))
        # the variable is used after the loop
        self.assertIn("while", event("for (var i = 0; i < 3; i++) {} x = i"))

    def test_elseif_and_comment(self):
        self.check("if (x > 1) y = 1; else if (x > 0) y = 2; else y = 3",
                   "if self.x > 1 then\n\tself.y = 1\nelseif self.x > 0 then\n\tself.y = 2\nelse\n\tself.y = 3\nend")

    def test_lua_keywords(self):
        code = event("var end_ = 1; local = 2; var nil = 3; x = local + nil + end_")
        self.assertNotRegex(code, r"self\.local\b|local nil\b")

    def test_script_functions_get_self(self):
        _, out = generate(scripts={"scr": "function hurt(n) { hp -= n; }\nfunction twice(n) { return n * 2; }"},
                          objects={"objA": {"events": {"Create_0": "hp = 9; hurt(twice(2));"}}})
        self.assertIn("function hurt(self, n)", out["scripts/scr/scr.gml"])
        self.assertIn("function twice(n)", out["scripts/scr/scr.gml"])
        self.assertIn("hurt(self, twice(2))", out["objects/objA/Create_0.gml"])

    def test_event_inherited(self):
        _, out = generate(objects={"objP": {"events": {"Create_0": "hp = 1"}},
                                   "objC": {"parent": "objP", "events": {"Create_0": "event_inherited(); hp = 2"}}})
        self.assertRegex(out["objects/objC/Create_0.gml"], r"inherited")

    def test_unsupported_and_unparsed(self):
        gen, out = generate(objects={"objA": {"events": {"Step_0": "physics_apply_force(1, 2, 3, 4);\nx = = 2;\ny = 1;"}}})
        code = out["objects/objA/Step_0.gml"]
        self.assertIn('gm.unsupported("physics_apply_force"', code)
        self.assertIn("TODO(gm2defold): unparsed", code)
        self.assertIn("self.y = 1", code)
        self.assertGreaterEqual(len(gen.todo), 2)

    def test_no_goto(self):
        self.assertNotRegex(event("for (var i = 0; i < 9; i++) { if (i == 2) continue; x = i; }"), r"\bgoto\b")


# Programs run in LuaJIT with gm/lib.lua and gm/ops.lua: (name, GML, expected output of log()).
# Global names must be unique, since all programs share one Lua state.
PROGRAMS = [
    ("arithmetic", "log(7 div 2); log(-7 div 2); log(-7 mod 3); log(7 % 4); log(5 & 3); log(5 | 3); log(5 ^ 3);"
                   "log(~5); log(1 << 4); log(-16 >> 2); log(2 + 3 * 4 - 1);", "3 -3 -1 3 1 7 6 -6 16 -4 13"),
    ("strings", 'var n = 3; log("a" + "b"); log("n=" + string(n)); log($"v{n + 1}!"); log(@"a\\b");', "ab n=3 v4! a\\b"),
    ("equality", 'var a = 0.1 + 0.2; log(a == 0.3); log(true == 1); log("a" == "a"); log("1" == 1); log(1 != 2);',
     "1 1 1 0 1"),
    ("truthiness", 'var a = 0, b = 0.4, c = 1; if a log("a"); if b log("b"); if c log("c"); if (!a) log("d");'
                   'log(a || c); log(a && c);', "c d 1 0"),
    ("ternary_falsy", 'var t = true; var r = t ? false : true; log(r); log(t ? 0 : 5); log(!t ? "x" : "y");', "0 0 y"),
    ("compound_in_expression", "var i = 1; log(i++); log(i); log(++i); log(i--); var a = [5]; log(a[0]++); log(a[0]);",
     "1 2 3 3 5 6"),
    ("for_continue_break", "for (var i = 0; i < 10; i++) { if (i == 1) continue; if (i == 4) break; log(i); }", "0 2 3"),
    ("nested_continue", "for (var i = 0; i < 3; i++) { for (var j = 0; j < 3; j++) { if (j == 1) continue;"
                        " if (i == 1) break; log(i * 10 + j); } }", "0 2 20 22"),
    ("while_continue", "var i = 0; while (i < 5) { i++; if (i == 2) continue; if (i == 4) break; log(i); }", "1 3"),
    ("do_until", "var i = 0; do { i++; if (i == 2) continue; log(i); } until (i >= 4);", "1 3 4"),
    ("repeat", "var n = 0; repeat (5) { n++; if (n == 2) continue; if (n > 3) break; log(n); }", "1 3"),
    ("loop_limit_changes", "var a = [1, 2]; for (var i = 0; i < array_length(a); i++) { if (i < 2) array_push(a, 9); log(a[i]); }",
     "1 2 9 9"),
    ("loop_var_changes", "for (var i = 0; i < 6; i++) { log(i); i++; }", "0 2 4"),
    ("loop_var_after", "for (var i = 0; i < 3; i++) {} log(i);", "3"),
    ("var_is_function_scoped", "if (true) { var v = 4; } log(v); for (var k = 0; k < 2; k++) { var w = k; } log(w);", "4 1"),
    ("switch_break", 'var s = "b"; switch (s) { case "a": log(1); break; case "b": log(2); break; default: log(3); }', "2"),
    ("switch_fallthrough", "for (var i = 0; i < 4; i++) { switch (i) { case 0: log(0); case 1: log(1); break;"
                           " case 2: case 3: log(23); break; } }", "0 1 1 23 23"),
    ("switch_default_middle", "for (var i = 0; i < 3; i++) { switch (i) { case 0: log(0); break; default: log(9); case 1: log(1); } }",
     "0 1 9 1"),
    ("switch_continue_in_loop", "for (var i = 0; i < 4; i++) { switch (i) { case 1: continue; case 2: if (i == 2) break; log(8); }"
                                " log(i); }", "0 2 3"),
    ("switch_return", "function sw_ret(n) { switch (n) { case 1: return 10; case 2: n = 5; break; default: return 0; } return n; }\n"
                      "log(sw_ret(1)); log(sw_ret(2)); log(sw_ret(3));", "10 5 0"),
    ("exit_in_loop", "function ex_loop() { for (var i = 0; i < 5; i++) { if (i == 1) continue; if (i == 3) return i; log(i); } return -1; }\n"
                     "log(ex_loop());", "0 2 3"),
    ("arrays", "var a = [1, 2, 3]; a[4] = 7; log(array_length(a)); log(a[3]); var b = []; b[2] = 1; log(array_length(b));"
               " var c; c[1][2] = 3; log(c[1][2]); log(array_length(c[1]));", "5 0 3 3 3"),
    ("array_of_false", "var a = array_create(3, false); a[1] = true; var n = 0; for (var i = 0; i < 3; i++) n += a[i]; log(n);", "1"),
    ("structs", 'var s = { a: 1, "b": 2, f: function(n) { return a + n; } }; s.a = 10; log(s.f(5)); log(s[$ "b"]);'
                ' s[$ "c"] = 3; log(s.c); log(variable_struct_exists(s, "zz"));', "15 2 3 0"),
    ("constructors", "function CgBase(_n) constructor { n = _n; static twice = function() { return n * 2; };"
                     " hi = function() { return n; } }\n"
                     "function CgChild(_n) : CgBase(_n + 1) constructor { m = 5; static sum = function() { return n + m; }; }\n"
                     "var c = new CgChild(1); var d = new CgChild(10); log(c.twice()); log(c.sum()); log(d.sum()); log(c.hi());"
                     " log(instanceof(c)); log(is_instanceof(c, CgBase));", "4 7 16 2 CgChild 1"),
    ("static_counter", "function cg_count() { static n = 0; n++; return n; }\ncg_count(); cg_count(); log(cg_count());", "3"),
    ("methods", "function cg_apply(f, v) { return f(v); }\nvar s = { k: 3 }; var m = method(s, function(v) { return v * k; });"
                " log(m(4)); log(cg_apply(m, 5)); log(cg_apply(function(v) { return v + 1; }, 5));", "12 15 6"),
    ("default_arguments", "function cg_def(a, b = 2, c = a + b) { return a + b + c; }\nlog(cg_def(1)); log(cg_def(1, 1)); log(cg_def(1, 1, 1));",
     "6 4 3"),
    ("argument_array", "function cg_args() { var t = 0; for (var i = 0; i < argument_count; i++) t += argument[i]; return t; }\n"
                       "log(cg_args(1, 2, 3)); log(cg_args());", "6 0"),
    ("try_catch", 'try { log(1); throw "x"; log(2); } catch (e) { log(e); } finally { log(3); }\n'
                  'try { throw { code: 7 }; } catch (e) { log(e.code); }', "1 x 3 7"),
    ("try_control_flow", "function cg_try() { for (var i = 0; i < 4; i++) { try { if (i == 1) continue; if (i == 2) return i; log(i); }"
                         " catch (e) { log(99); } } return -1; }\nlog(cg_try());", "0 2"),
    ("enums_and_macros", "#macro CG_M 5\nenum CgE { A, B = 4, C }\nlog(CG_M + CgE.C); log(CgE.A);", "10 0"),
    ("globals", "global.cg = 2; globalvar cg_gv; cg_gv = 3; log(global.cg + cg_gv);", "5"),
    ("nullish", "var a = undefined; log(a ?? 4); a ??= 6; log(a); a ??= 7; log(a);", "4 6 6"),
    ("short_circuit", "var a = undefined; if (a != undefined && a.b > 1) log(1); else log(2);", "2"),
    ("callback_order", "var a = [3, 1, 2]; array_sort(a, function(p, q) { return p - q; }); log(a[0]); log(a[2]);", "1 3"),
    ("lua_names", "var end_ = 1; var nil = 2; var repeat_ = 3; log(end_ + nil + repeat_);", "6"),
    ("evaluation_order", "var a = [0, 0, 0]; var i = 0; a[i++] = i; a[i] += 5; log(a[1]); log(i);", "5 1"),
    ("dynamic_plus", 'function cg_plus(a, b) { return a + b; }\nlog(cg_plus(1, 2)); log(cg_plus("a", "b"));', "3 ab"),
    ("with_struct", "var s = { v: 1 }; with (s) { v = 8; } log(s.v);", "8"),
]

PRELUDE = r"""
global = {}
gm = {}
local out
function log(v) if v == true then v = 1 elseif v == false then v = 0 end out[#out + 1] = str(v) end
gm.each = function(t, f) f(t) end
function with_(t, f) f(t) end
first = function(t) return t end
local failure
gm.report = function(where, err) failure = err end
LIB()
OPS()(gm)
function RUN(name, chunk)
	out, failure = {}, nil
	gm.current = {}
	local f, err = loadstring(chunk, "=" .. name)
	if f then
		local ok, e = xpcall(function() f() gm.run_script_init() end, debug.traceback)
		err = not ok and e or failure
	end
	print("@@" .. name .. "@" .. (err and ("ERROR " .. tostring(err)) or table.concat(out, " ")) .. "@@")
end
"""


def program(src):
    """Lua of a script; log() is a test function, not a GML one."""
    log = "function log(v) {}\n"
    _, out = generate(scripts={"scrLog": log, "scr": src})
    return out["scripts/scr/scr.gml"]


@unittest.skipUnless(luajit(), "no LuaJIT found (set LUAJIT)")
class Run(unittest.TestCase):
    """The generated code behaves like the GML."""

    def test_programs(self):
        def read(name):
            with open(os.path.join(ROOT, "template", "gm", name), encoding="utf-8") as f:
                return f.read()
        lua = ["local LIB = function(...)\n%s\nend\nlocal OPS = function(...)\n%s\nend\n" % (read("lib.lua"), read("ops.lua")),
               PRELUDE]
        code = {}
        for name, src, _ in PROGRAMS:
            code[name] = program(src)
            lua.append("RUN('%s', [=======[\n%s\n]=======])\n" % (name, code[name]))
        r = subprocess.run([luajit(), "-"], input="".join(lua).encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=60)
        text = r.stdout.decode(errors="replace").replace("\r\n", "\n")
        got = dict(re.findall(r"@@(\w+)@(.*?)@@\n", text, re.S))
        self.assertTrue(got, text)
        for name, _, want in PROGRAMS:
            with self.subTest(name):
                self.assertEqual(got.get(name), want, "\n" + code[name])


if __name__ == "__main__":
    unittest.main()
