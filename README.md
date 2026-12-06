# gm2defold

**Convert GameMaker projects to Defold.**

gm2defold reads a GameMaker 2.3+ / 2024 project (`.yyp`) and produces a Defold project that runs
on a small GameMaker-compatible Lua runtime. The runtime keeps the GML function names, the event
model and the room semantics, so ported code looks almost the same as the original.

> [!IMPORTANT]
> **Project status: asset converter + runtime.** gm2defold converts all assets and metadata
> automatically. It does not translate GML to Lua yet: it writes Lua stubs that contain the
> original GML, and you port the logic by hand.
> An automatic GML→Lua transpiler is in progress. Its first two stages are complete: the GML
> lexer and parser, and the semantic pass that resolves every identifier of a project (`gml/`).
> The converter doesn't use them to generate code yet (see [GML front end](#gml-front-end)).

---

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Usage](#usage)
- [How it works](#how-it-works)
- [GML front end](#gml-front-end)
- [Project layout](#project-layout)
- [Supported features](#supported-features)
- [Testing your port](#testing-your-port)
- [Roadmap](#roadmap)
- [Contributing](#contributing)

---

## Features

- **Sprites** are packed into paged texture atlases. Origins, bounding boxes, animation speed and
  frame count are kept. `--trim` crops transparent borders.
- **Sounds** become Defold sound components (`.ogg` / `.wav`).
- **Rooms** carry over every instance, layer, view, creation code, the room order and the game speed.
- **Objects** keep their parent chain, sprite, visibility, persistence and Variable Definitions,
  including per-instance overrides.
- **Fonts** map to a built-in monospace font scaled to the GameMaker point size.
- **Input** gets a full keyboard and mouse binding with GameMaker key codes.
- **The runtime** (`template/gm/`) has about 2,500 lines of Lua implementing instances, events,
  alarms, collisions, motion, drawing, text, views, audio, input, ds_* structures, arrays, strings
  and INI saving, all under the GML names.
- **Re-running the converter is safe.** Generated files are refreshed, but stubs you have already
  ported are never overwritten.
- **There is a headless build and test loop.** You can build, run, script input and take
  screenshots from the command line.

## Requirements

| Requirement | Notes |
|---|---|
| Python 3.8+ | Standard library only, nothing to install with pip. |
| [Defold](https://defold.com) | The editor install provides `bob` (the builder) and its bundled JDK. |
| Windows + WSL | `build.sh` and `run.sh` are bash scripts that call the Windows Defold install and engine. |

> [!NOTE]
> `build.sh` expects Defold at `C:\defold` (`/mnt/c/defold`) and uses the newest
> `packages/defold-<sha>.jar` and `packages/jdk-*` it finds there, so editor updates don't break it.
> Set `DEFOLD_DIR`, `BOB_JAR` or `JAVA` to use a different install, jar or JDK.

## Quick start

```bash
cd gm2defold

# 1. Convert
python3 gm2defold.py "/path/to/MyGame" ../MyGameDefold --title "My Game"

# 2. Port the GML in ../MyGameDefold/game/**/*.lua

# 3. Build (Lua syntax errors show up here)
./build.sh ../MyGameDefold

# 4. Run for 8 seconds and take a screenshot
./run.sh ../MyGameDefold 8 /tmp/mygame
```

You can also open `../MyGameDefold/game.project` in the Defold editor and use **Project ▸ Build**.

## Usage

```
python3 gm2defold.py <gamemaker_project_dir> <defold_output_dir> [options]
```

| Option | Description |
|---|---|
| `--title T` | Window and project title. |
| `--width W`, `--height H` | Override the display size (by default it comes from the first room's view or size). |
| `--page N` | Atlas page size in pixels (default `2048`). |
| `--trim` | Trim transparent borders of large images in the atlas to save texture memory. |
| `--extra-sounds DIR` | `<name>.wav/.ogg` files that replace project sounds with the same name (for example converted mp3s). Any other files there are added as extra sounds. |
| `--extra-sprites DIR` | Sprites made outside GameMaker. `DIR/sprites.json` describes them (see below). |
| `--force-stubs` | Regenerate the object and script stubs. **This overwrites ported code.** |

`sprites.json` format for `--extra-sprites`:

```json
{
  "spr_enemy": { "xo": 8, "yo": 8, "frames": ["enemy_0.png", "enemy_1.png"],
                 "speed": 1, "speed_type": 1, "bbox": [0, 0, 15, 15] }
}
```

`speed_type` is `1` for frames per game frame and `0` for frames per second.

### Build and run scripts

```bash
./build.sh <project_dir> [extra bob args]
./run.sh   <project_dir> [seconds=6] [screenshot_prefix] [autotest_script]
```

`run.sh` starts the built game with the bundled Windows engine and prints the engine log (Lua
errors and `print` output). It saves `<prefix>_<t>s.png` screenshots at the times listed in
`SHOT_TIMES` (for example `SHOT_TIMES="2 5 7"`). Each project runs under its own process name, so
several games can run at the same time.

## How it works

```
 GameMaker project (.yyp)                      Defold project
 ├── sprites/   ─────────────────────────────▶ assets/  (paged atlas)
 ├── sounds/    ─────────────────────────────▶ sounds/  (sound components)
 ├── rooms/, objects/, fonts/  (metadata) ───▶ game/meta.lua
 ├── objects/*.gml, scripts/*.gml  ──────────▶ game/objects/*.lua, game/scripts/*.lua   (stubs)
 └── room / instance creation code ──────────▶ game/room_code.lua                       (stubs)
                                               gm/        GameMaker-compatible runtime
                                               main/      collection, material, font, main.script
                                               game.project, input/
```

Every object becomes a global Lua table, and every event becomes a function on it:

```lua
-- game/objects/obj_player.lua
local O = obj_player

--[=[
Step_0.gml
x += (keyboard_check(vk_right) - keyboard_check(vk_left)) * spd;
]=]
function O.step(self)
	self.x = self.x + (num(keyboard_check(vk_right)) - num(keyboard_check(vk_left))) * self.spd
end

return O
```

The runtime runs the GameMaker event order every frame: begin step, alarms, step, collisions,
end step, then the draw events. It inherits events through parents, calls `draw_self()` when an
object has no draw event, and handles room transitions and persistent instances.

## GML front end

`gml/` is a standalone GML 2.3+ front end: a lexer, a parser and a semantic pass. It is the first
part of the planned transpiler, and code generation will be built on top of it.

### Parser

- **Lexer** (`gml/lexer.py`):
  - Numbers in every GML form: `$FF`, `0x`, `0b`, `.5`, `1_000` and `#RRGGBB` colours.
  - Strings: normal ones with escapes, `@"..."` verbatim strings and `$"{expr}"` templates.
  - `#macro` (including `config:` and `\` line continuation) and `#region`.
  - All operators, including `div mod and or xor not`, `??` / `??=` and the accessors
    `[| [? [# [@ [$`.
  - Semicolons are optional.
- **Parser** (`gml/parser.py`) is a recursive-descent parser covering every statement and
  expression form:
  - Control flow: `if`/`while`/`do..until`/`for`/`repeat`, `switch` with fall-through, `with`,
    `try`/`catch`/`finally` and `throw`.
  - Declarations: `var`, `globalvar`, `static`, functions (including constructors and
    inheritance) and `enum`.
  - Expressions: struct and array literals, `new` and function expressions.
  - GameMaker precedence: bitwise operators bind tighter than comparisons, and `=` inside an
    expression means `==`.
- **Macros** are substituted token by token, project-wide, as GameMaker does. Macro bodies don't
  have to be complete expressions (`#macro SPAWN new Enemy`).
- **Error recovery**: a statement that doesn't parse becomes an `Unparsed` node holding its
  source text, and parsing continues with the next statement. `parse()` never raises.
- **AST**: every node kind and its fields are documented in `gml/ast.py`.

```python
from gml import parse, collect_macros, dump

macros = {}
for src in all_gml_sources:            # macros are global to the project
    macros.update(collect_macros(src))
prog = parse(src, filename="obj_player/Step_0.gml", macros=macros)
for err in prog.errors:
    print(err)                          # file:line:col: message
print(dump(prog.body[0]))               # (Assign += x (Binary * spd 2))
```

From the command line, run inside `gm2defold/`:

```bash
python3 -m gml path/to/MyGame            # parse every .gml file, report errors
python3 -m gml --dump file.gml           # print the AST
python3 -m gml --tokens file.gml         # print the token stream
```

### Semantic pass

`gml/scope.py` loads a whole project (`gml/project.py` reads the `.yyp`: object events, scripts,
room and instance creation code) and resolves every identifier the way GameMaker does:

- **What each name is**: a local (`var`, parameter), a built-in instance variable (`x`,
  `image_index`), an instance or struct variable (`self.name` in Lua), a global (`globalvar`,
  `global.x`, script-level variables), a built-in global (`room`, `mouse_x`), an enum member
  (inlined as a constant), an asset, a user script function, or a runtime function or constant.
- **What `self` is** in each piece of code: the instance in events, the struct in constructors
  and struct-literal methods, the `with` target inside `with`, the global struct at script top
  level, and the *caller's* instance in script functions.
- **Which script functions need their caller's instance**: a function that reads or writes
  instance variables implicitly (directly, in a method it creates, or by calling such a
  function outside a `with`) gets `needs_self`, so the generated Lua can pass `self` to it.
  Functions that only call implicit-self built-ins (`place_meeting`, `instance_destroy()`) are
  marked `uses_current` instead, because the runtime handles those through `gm.current`.
- **Member access**: `objX.var` (first instance on read, every instance on write), `global.x`,
  `EnumName.member` (with its constant value) and plain field access.
- **Lua names**: locals and script functions that would clash with Lua keywords, Lua/Defold
  globals or runtime helpers (`end`, `next`, `msg`, `str`, ...) are renamed, and GML `string()`
  maps to the runtime's `str()`.
- **Diagnostics** (with file and line): built-in functions, variables and constants that the
  runtime doesn't implement, names that are read but never assigned anywhere, unknown enum
  members, globals that are never assigned, and asset names that would overwrite a Lua or Defold
  global.

The runtime's list of functions is read from `template/gm/*.lua`, so the diagnostics stay
correct as the runtime grows.

```python
from gml import load_project, analyze

a = analyze(load_project("path/to/MyGame"))
a.functions["scr_move"].needs_self      # True if it uses the calling instance's variables
for d in a.diagnostics:
    print(d)                             # objects/obj_x/Step_0.gml:12: error: function 'foo' ...
```

```bash
python3 -m gml --scope path/to/MyGame               # diagnostics + summary
python3 -m gml --scope --functions path/to/MyGame   # script functions and their use of self
python3 -m gml --scope --symbols path/to/MyGame     # how every identifier was resolved
```

## Project layout

```
gm2defold/
├── gm2defold.py        Converter
├── build.sh            Headless build with bob
├── run.sh              Run, log, screenshot, scripted input
├── gml/                GML front end: lexer, parser, AST, project loader, semantic pass
├── tests/              Unit tests (python3 -m unittest discover -s tests)
├── template/
│   ├── gm/             Runtime: gm.lua, draw.lua, audio.lua, lib.lua
│   ├── main/           main.script, sprite material/shaders, font
│   └── game.project
├── tools/
│   └── mp3towav.ps1    mp3 → wav (Defold has no mp3 support)
```

## Supported features

| Area | Status |
|---|---|
| Objects, parents, `event_inherited`, user events | ✅ |
| Create / Step / Draw / Alarm / Destroy / Room & Game events | ✅ |
| Mouse, keyboard and collision events | ✅ |
| `with`, `other`, `instance_*`, `place_meeting`, `collision_*` | ✅ |
| Built-in motion (`speed`, `direction`, `gravity`, `friction`) | ✅ |
| Sprites, `draw_*`, blending, alpha, `gpu_set_fog` flashes | ✅ |
| Text (`draw_text*`, `string_width/height`) | ✅ one built-in monospace font |
| Views and cameras (view 0, follow object, borders) | ✅ |
| Audio (`audio_play_sound`, gain, pitch, stop) | ✅ |
| Arrays (0-based), strings, maths, ds_list / ds_map / ds_grid, structs | ✅ |
| INI saving (`ini_*`) | ✅ |
| Collision masks | ⚠️ bounding boxes only (rotated masks become rotated AABBs) |
| mp3 sounds | ⚠️ convert them first with `tools/mp3towav.ps1` |
| Surfaces, `sprite_create_from_surface` | ❌ stubs; pre-render the art instead |
| Shaders, tile layers, paths, sequences, particles, gamepads | ❌ |

## Testing your port

`run.sh` takes an **autotest script**: a `;`-separated list of `tick:action` entries. The game runs
at 60 ticks per second at room speed 60.

```bash
./run.sh ../MyGameDefold 10 /tmp/shot \
  "30:kd=39;90:ku=39;100:kp=32;120:click=512,360;200:room=rmLevel2;220:eval=first(objPlayer).hp;400:quit"
```

| Action | Meaning |
|---|---|
| `kd=K` / `ku=K` / `kp=K` | Key down / up / press (GameMaker key code, for example `vk_right` = 39, `A` = 65) |
| `mm=X,Y` | Move the mouse (display pixels) |
| `md=1` / `mu=1` | Mouse button down / up |
| `click=X,Y` | Move the mouse there and left-click |
| `room=NAME` | Jump to a room |
| `eval=EXPR` | Print the value of a Lua expression |
| `quit` | Exit |

Errors inside events are caught and printed once with a traceback (`ERROR in objX: ...`), and the
game keeps running, so check the log after every run.

## Roadmap

The main goal is a **fully automatic GML → Lua transpiler**, so a GameMaker project converts into a
playable Defold project with no manual porting. The planned steps are:

- [x] GML lexer and parser (GML 2.3+ syntax, structs, methods, constructors, error recovery)
- [x] Scope resolution (locals, instance variables, globals, assets, script functions)
- [ ] Lua code generation that applies the rules automatically (Lua 5.1 / HTML5 safe)
- [ ] Runtime coverage: surfaces through render targets, audio buffers, automatic mp3 conversion
- [ ] A conversion report and `--strict` mode
- [ ] An end-to-end test suite against a corpus of GameMaker projects

## Contributing

- Run the unit tests (`python3 -m unittest discover -s tests`) after you change `gml/`.
- Run `./build.sh` on at least one converted project after you change the runtime or the converter.
- Keep the converter dependency-free (Python standard library only).
- Generated Lua must run on both LuaJIT and plain Lua 5.1 (no `goto`).
- Runtime additions belong in `template/gm/`, not in individual converted projects.
