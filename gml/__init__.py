"""GML (GameMaker Language) to Lua: lexer, parser, AST, project model, semantic pass, type inference
and code generator.

    from gml import parse
    prog = parse(source, filename="obj_player/Step_0.gml")
    for err in prog.errors: print(err)

    from gml import load_project, analyze
    a = analyze(load_project("path/to/MyGame"))     # resolves every identifier
    for d in a.diagnostics: print(d)

    from gml import Generator
    gen = Generator(a)
    for u in a.project.units(): print(gen.unit(u))  # Lua code
    for u, line, message in gen.todo: ...           # what needs attention
"""
from .lexer import Token, LexError, tokenize
from .ast import Node, dump
from .parser import Parser, ParseError, parse, collect_macros
from .project import Project, CodeUnit, GMObject, load_project
from .scope import Analysis, Diagnostic, FunctionInfo, Symbol, analyze
from .codegen import Generator

__all__ = ["Token", "LexError", "tokenize", "Node", "dump",
           "Parser", "ParseError", "parse", "collect_macros",
           "Project", "CodeUnit", "GMObject", "load_project",
           "Analysis", "Diagnostic", "FunctionInfo", "Symbol", "analyze", "Generator"]
