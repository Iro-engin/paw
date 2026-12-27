"""Exact identifier occurrences in a decoded file snapshot, without executing it."""
import ast
from collections import defaultdict
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
import tokenize
from typing import Literal


@dataclass(frozen=True)
class Occurrence:
    path: str
    line: int
    column: int
    kind: Literal["definition", "reference"]


def _python(source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return
    # AST positions are UTF-8 offsets. Python normalizes names, so their
    # spelling and width must come from the original tokens.
    starts, ends = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.arg)):
            starts[node.lineno, node.col_offset] = (
                isinstance(node, ast.arg) or isinstance(node.ctx, ast.Store)
            )
        elif isinstance(node, ast.Attribute):
            ends[node.end_lineno, node.end_col_offset] = isinstance(node.ctx, ast.Store)

    declaration = False
    for tok in tokenize.generate_tokens(StringIO(source).readline):
        if tok.type != tokenize.NAME:
            continue
        row, column = tok.start
        offset = column if tok.line.isascii() else len(tok.line[:column].encode())
        end = offset + len(tok.string.encode())
        kind = starts.get((row, offset), ends.get((row, end)))
        if declaration or kind is not None:
            yield tok.string, row, column, declaration or kind
        declaration = tok.string in {"def", "class"}


_NAME_DECLARATIONS = {
    "function_declaration", "function_expression", "class_declaration", "class", "method_definition",
    "variable_declarator", "type_alias_declaration", "interface_declaration", "method_signature",
    "generator_function_declaration", "generator_function", "public_field_definition",
    "property_signature", "function_signature",
}
_BINDING_FIELDS = {
    "field_definition": "property",
    "required_parameter": "pattern", "optional_parameter": "pattern",
    "arrow_function": "parameter", "catch_clause": "parameter",
}
_PATTERN_FIELDS = {
    "assignment_pattern": "left", "object_assignment_pattern": "left", "pair_pattern": "value",
}


def _web_definition(node):
    """Follow binding positions only, stopping at keys and default expressions."""
    while (parent := node.parent) is not None:
        kind = parent.type
        if kind == "formal_parameters":
            return True
        if kind == "for_in_statement":
            return (parent.child_by_field_name("kind") is not None
                    and node == parent.child_by_field_name("left"))
        if kind in _PATTERN_FIELDS:
            if node != parent.child_by_field_name(_PATTERN_FIELDS[kind]):
                return False
        elif kind not in {"object_pattern", "array_pattern", "rest_pattern"}:
            field = "name" if kind in _NAME_DECLARATIONS else _BINDING_FIELDS.get(kind)
            return field is not None and node == parent.child_by_field_name(field)
        node = parent
    return False


def _web(source, suffix):
    try:
        from tree_sitter import Language, Parser
        if suffix in {".js", ".jsx", ".cjs", ".mjs"}:
            from tree_sitter_javascript import language
        elif suffix == ".tsx":
            from tree_sitter_typescript import language_tsx as language
        else:
            from tree_sitter_typescript import language_typescript as language
    except ImportError:
        return
    data = source.encode()
    root = Parser(Language(language())).parse(data).root_node
    if root.has_error:
        return
    lines = data.split(b"\n")
    ascii_only = data.isascii()
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "import_statement" or (
            node.type == "export_statement" and node.child_by_field_name("source") is not None
        ):
            continue
        stack.extend(reversed(node.named_children))
        if node.type not in {"identifier", "property_identifier", "shorthand_property_identifier",
                             "shorthand_property_identifier_pattern", "type_identifier"}:
            continue
        parent = node.parent
        if parent.type == "export_specifier" and node == parent.child_by_field_name("alias"):
            continue
        if parent.type == "jsx_attribute" or (
            parent.type in {"pair", "pair_pattern"} and node == parent.child_by_field_name("key")
        ):
            continue
        row, offset = node.start_point
        column = offset if ascii_only else len(lines[row][:offset].decode())
        yield node.text.decode(), row + 1, column, _web_definition(node)


def occurrences(path: str, source: str) -> dict[str, list[Occurrence]]:
    suffix = Path(path).suffix.lower()
    if suffix not in {".py", ".pyi", ".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx"}:
        return {}
    entries = _python(source) if suffix in {".py", ".pyi"} else _web(source, suffix)
    by_name = defaultdict(list)
    for name, line, column, definition in entries:
        kind = "definition" if definition else "reference"
        by_name[name].append(Occurrence(path, line, column + 1, kind))
    return dict(by_name)


def python_import_lines(source: str) -> dict[str, list[int]]:
    """Index all absolute Python imports for one decoded snapshot."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    lines = defaultdict(set)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                lines[item.name].add(node.lineno)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            lines[node.module].add(node.lineno)
            for item in node.names:
                lines[f"{node.module}.{item.name}"].add(node.lineno)
    return {name: sorted(rows) for name, rows in lines.items()}


def python_dependencies(source, module):
    """Absolute module imports. Keep local aliases and relative paths out of the result."""
    return python_import_lines(source).get(module, [])
