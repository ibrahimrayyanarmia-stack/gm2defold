"""GML (GameMaker Language) front end: lexer, parser, AST, project model and semantic pass.

    from gml import parse
    prog = parse(source, filename="obj_player/Step_0.gml")
    for err in prog.errors: print(err)

    from gml import load_project, analyze
    a = analyze(load_project("path/to/MyGame"))     # resolves every identifier
    for d in a.diagnostics: print(d)
"""
from .lexer import Token, LexError, tokenize
from .ast import Node, dump
from .parser import Parser, ParseError, parse, collect_macros
from .project import Project, CodeUnit, GMObject, load_project
from .scope import Analysis, Diagnostic, FunctionInfo, Symbol, analyze

__all__ = ["Token", "LexError", "tokenize", "Node", "dump",
           "Parser", "ParseError", "parse", "collect_macros",
           "Project", "CodeUnit", "GMObject", "load_project",
           "Analysis", "Diagnostic", "FunctionInfo", "Symbol", "analyze"]
