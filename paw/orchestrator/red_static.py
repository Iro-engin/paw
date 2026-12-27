"""Conservative draft diagnostics. Never import either the test or the product."""
import ast
import builtins
import re
from collections import Counter

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _bindings(tree):
    """Overcount nested bindings to abstain on shadowing and reassignment."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            yield node.id
        elif isinstance(node, ast.alias):
            yield node.asname or node.name.split(".")[0]
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            yield node.name
        elif isinstance(node, ast.arg):
            yield node.arg
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            yield node.name
        elif isinstance(node, ast.MatchMapping):
            yield node.rest


def _signatures(root, scope, tree):
    imports = {n.module: n for n in tree.body if isinstance(n, ast.ImportFrom) and not n.level}
    for name in scope[:8]:
        if not re.fullmatch(r"paw/(?:\w+/)*\w+\.py", name):
            continue
        statement = imports.get(name[:-3].replace("/", "."))
        if not statement:
            continue
        file = root / name
        try:
            if file.resolve() != file or not file.is_file() or file.stat().st_size > 200_000:
                continue
            product = ast.parse(file.read_bytes())
        except (SyntaxError, ValueError, RecursionError, OSError, RuntimeError):
            continue
        counts = Counter(_bindings(product))
        functions = {n.name: n.args for n in product.body if isinstance(n, _FUNCTIONS)
                     and not n.decorator_list and counts[n.name] == 1}
        for item in statement.names:
            if item.name in functions:
                yield item.asname or item.name, functions[item.name]


def _mismatch(args, call):
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return False
    count = len(call.args)
    positional = args.posonlyargs + args.args
    if count > len(positional) and not args.vararg:
        return True
    keys = {k.arg for k in call.keywords}
    if not args.kwarg and keys - {a.arg for a in args.args + args.kwonlyargs}:
        return True
    for i, arg in enumerate(positional):
        by_name = i >= len(args.posonlyargs) and arg.arg in keys
        if i < count and by_name:
            return True
        if i >= count and not by_name and i < len(positional) - len(args.defaults):
            return True
    return any(default is None and arg.arg not in keys
               for arg, default in zip(args.kwonlyargs, args.kw_defaults))


def _calls(node):
    # Context managers and handlers may intentionally observe a binding error.
    # Unknown suppressors are left to the regular independent review and RED.
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return
    if isinstance(node, (ast.Try, ast.TryStar)) and node.handlers:
        for branch in (*node.handlers, *node.orelse, *node.finalbody):
            yield from _calls(branch)
        return
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        yield node
    for child in ast.iter_child_nodes(node):
        yield from _calls(child)


def diagnose(root, tree, data):
    if not data["red_scope"]:
        return None  # Unscoped legacy drafts still undergo independent alignment.
    bindings = Counter(_bindings(tree))
    if "*" in bindings or any(isinstance(n, ast.Name) and n.id in {"globals", "exec", "locals"}
                              for n in ast.walk(tree)):
        return None
    # The initial RED may deliberately specify a future API. Only a supplementary
    # draft targets an existing frozen interface.
    known = dict(_signatures(root, data["red_scope"], tree)) if "supplement_for" in data else {}
    for test in tree.body:
        if not isinstance(test, _FUNCTIONS) or not test.name.startswith("test_"):
            continue
        for statement in test.body:
            for call in _calls(statement):
                name = call.func.id
                if not bindings[name] and name not in vars(builtins):
                    return f"RED_UNDEFINED:{call.lineno}"
                if bindings[name] == 1 and name in known and _mismatch(known[name], call):
                    return f"RED_ARGUMENTS:{call.lineno}"
    return None
