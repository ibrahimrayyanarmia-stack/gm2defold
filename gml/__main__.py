"""Command line front end for the GML parser and code generator.

    python3 -m gml FILE_OR_DIR...          parse, report errors (exit status 1 if any)
    python3 -m gml --dump FILE...          also print the AST of each file
    python3 -m gml --tokens FILE...        print the token stream

    python3 -m gml --scope PROJECT_DIR...  semantic pass over a GameMaker project (.yyp): print
                                           diagnostics and a summary (exit status 1 on errors)
        --functions                        also list script functions and their use of self
        --symbols                          also list how every identifier was resolved
        -v                                 include info diagnostics
    python3 -m gml --lua PROJECT_DIR...    print the Lua generated for every event and script

Directories are searched recursively for *.gml. Macros from every file given are collected
first, as GameMaker does for a whole project.
"""
import argparse, os, sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "gml"

from gml import tokenize, parse, collect_macros, dump


def gml_files(paths):
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs.sort()
                for f in sorted(files):
                    if f.endswith(".gml"):
                        yield os.path.join(root, f)
        else:
            yield p


def read(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        return f.read()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m gml", description=__doc__.split("\n")[0])
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--dump", action="store_true", help="print the AST")
    ap.add_argument("--tokens", action="store_true", help="print tokens")
    ap.add_argument("-q", "--quiet", action="store_true", help="only print the summary")
    ap.add_argument("--scope", action="store_true", help="analyze GameMaker project directories")
    ap.add_argument("--lua", action="store_true", help="print the Lua code of GameMaker project directories")
    ap.add_argument("--functions", action="store_true", help="with --scope: list script functions")
    ap.add_argument("--symbols", action="store_true", help="with --scope: list identifier resolutions")
    ap.add_argument("-v", "--verbose", action="store_true", help="with --scope: info diagnostics too")
    a = ap.parse_args(argv)
    if a.lua:
        return lua_main(a)
    if a.scope:
        return scope_main(a)

    files = list(gml_files(a.paths))
    sources = {f: read(f) for f in files}
    macros = {}
    for f in files:
        macros.update(collect_macros(sources[f]))

    nerr = nstmt = nlines = 0
    for f in files:
        src = sources[f]
        nlines += src.count("\n") + 1
        if a.tokens:
            toks, _ = tokenize(src)
            for t in toks:
                print(f"{t.line}:{t.col}\t{t.type}\t{t.value!r}")
        prog = parse(src, filename=f, macros=macros)
        nstmt += sum(1 for n in prog.walk() if n is not prog)
        if a.dump:
            print(f"== {f}")
            for s in prog.body:
                print(dump(s))
        for e in prog.errors:
            nerr += 1
            if not a.quiet:
                print(e)
    print(f"{len(files)} files, {nlines} lines, {nstmt} nodes, {len(macros)} macros, "
          f"{nerr} errors", file=sys.stderr)
    return 1 if nerr else 0


def lua_main(a):
    from gml import Generator, load_project, analyze
    sys.setrecursionlimit(20000)
    for path in a.paths:
        gen = Generator(analyze(load_project(path)))
        for u in gen.analysis.project.units():
            code = gen.unit(u)
            if not a.quiet:
                print("-- %s\n%s\n" % (u.where, code))
        sys.stdout.flush()
        for u, line, message in gen.todo:
            print("%s:%d: %s" % (u.where, line, message), file=sys.stderr)
    return 0


def scope_main(a):
    from gml.project import load_project
    from gml.scope import analyze
    status = 0
    for path in a.paths:
        proj = load_project(path)
        an = analyze(proj)
        print("== %s (%s)" % (proj.name, path))
        if a.symbols:
            for u in proj.units():
                for n in u.program.walk():
                    sym = getattr(n, "sym", None)
                    if n.kind == "Ident" and sym is not None:
                        extra = (" -> " + sym.lua) if sym.lua and sym.lua != sym.name else ""
                        print("%s:%d\t%s\t%s%s%s" % (u.where, n.line, n.name, sym.kind,
                                                     " (write)" if sym.write else "", extra))
        if a.functions:
            for name, f in sorted(an.functions.items()):
                flags = [k for k in ("needs_self", "uses_self", "uses_other", "uses_current", "referenced")
                         if getattr(f, k)]
                lua = " -> " + f.lua if f.lua != name else ""
                print("%s:%d\t%s %s(%s)%s\t%s" % (f.unit.where, f.line, f.kind, name,
                                                   ", ".join(f.params), lua, " ".join(flags)))
        nerr = 0
        for d in an.diagnostics:
            nerr += d.severity == "error"
            if (d.severity != "info" or a.verbose) and not a.quiet:
                print(d)
        counts = {}
        for d in an.diagnostics:
            counts[d.severity] = counts.get(d.severity, 0) + 1
        units = list(proj.units())
        sys.stdout.flush()
        print("%d code units, %d identifiers, %d script functions (%d need self), %d enums; "
              "%d errors, %d warnings, %d info" % (
                  len(units), sum(an.counts.values()), len(an.functions),
                  sum(f.needs_self for f in an.functions.values()), len(an.enums),
                  counts.get("error", 0), counts.get("warning", 0), counts.get("info", 0)),
              file=sys.stderr)
        status = status or (1 if nerr else 0)
    return status


if __name__ == "__main__":
    sys.exit(main())
