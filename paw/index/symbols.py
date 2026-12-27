# -*- coding: utf-8 -*-
"""
Worktree-local candidate locations with a text fallback.
Handles differential updates to the local structure index.
"""

import os
from typing import Set, Dict, List, Optional
from dataclasses import dataclass
from pathlib import Path

from .structure import Occurrence, occurrences, python_import_lines


@dataclass
class SymbolHit:
    path: str
    line: int


def parse_symbols(file_path: str, *, content: Optional[str] = None) -> List[SymbolHit]:
    """Collect candidate lines from the same snapshot used for change detection."""
    if content is None:
        content = Path(file_path).read_text(encoding="utf-8")
    return [SymbolHit(file_path, n) for n, line in enumerate(content.splitlines(), 1)
            if line.strip()]


class SymbolIndex:
    """Manages symbol indexing with differential update support."""
    
    def __init__(self, repo_name: str, root_path: str, revision: str):
        self.repo_name = repo_name
        self.root_path = root_path
        self.revision = revision
        self.indexed_files: Dict[str, str] = {}  # relative path -> decoded content
        self.symbols: Dict[str, List[int]] = {}
        self._structure: dict[str, dict[str, list[Occurrence]]] = {}
        self._imports: dict[str, dict[str, list[int]]] = {}
        self.file_symbols: Dict[str, List[SymbolHit]] = {}
        self.supported_languages: Set[str] = {"python", "javascript", "typescript"}
        self.root_path_obj = Path(root_path).resolve()

    def refresh(self) -> None:
        """Include stale names so removals are processed alongside existing paths."""
        root = self.root_path_obj
        names = set(self.indexed_files)
        for directory, folders, files in os.walk(root):
            folders[:] = [d for d in folders if d != ".git" and not (Path(directory) / d).is_symlink()]
            for filename in files:
                names.add((Path(directory) / filename).relative_to(root).as_posix())
        self.update_index(sorted(names))

    def update_index(self, file_paths: List[str]) -> None:
        """Only refresh requested files inside this worktree."""
        root = self.root_path_obj
        for supplied in file_paths:
            path = root / supplied
            if not path.is_relative_to(root):
                continue
            parts = path.relative_to(root).parts
            if ".." in parts or ".git" in parts:
                continue
            name = path.relative_to(root).as_posix()
            try:
                content = (path.read_text(encoding="utf-8")
                           if path.resolve() == path and path.is_file() else None)
            except (OSError, UnicodeError, RuntimeError):
                content = None
            if content is not None and self.indexed_files.get(name) == content:
                continue
            self._structure.pop(name, None)
            self._imports.pop(name, None)
            if content is None:
                self.indexed_files.pop(name, None)
                self.file_symbols.pop(name, None)
                self.symbols.pop(name, None)
            else:
                hits = parse_symbols(str(path), content=content)
                self.file_symbols[name] = hits
                self.symbols[name] = [hit.line for hit in hits]
                self.indexed_files[name] = content

    def search(self, text: str) -> List[SymbolHit]:
        """Filter candidate locations against the cached text, including unknown languages."""
        if not text:
            return []
        matches = []
        for name, content in self.indexed_files.items():
            lines = content.splitlines()
            for hit in self.file_symbols[name]:
                if text in lines[hit.line - 1]:
                    matches.append(SymbolHit(path=name, line=hit.line))
        return matches

    def search_symbol(self, name: str) -> list[Occurrence]:
        """Find exact identifier sites. Never substitute text matches for syntax."""
        return self._search_symbol(name, tests_only=False)

    def _search_symbol(self, name: str, *, tests_only: bool) -> list[Occurrence]:
        if not name:
            return []
        matches = []
        for path, source in self.indexed_files.items():
            if tests_only:
                file = Path(path)
                if not (file.match("test_*.py") or file.match("*_test.py") or
                        file.stem.endswith((".test", ".spec"))):
                    continue
            if path not in self._structure:
                self._structure[path] = occurrences(path, source)
            matches.extend(self._structure[path].get(name, ()))
        return sorted(matches, key=lambda hit: (hit.path, hit.line, hit.column))

    def import_sites(self, module: str) -> list[SymbolHit]:
        """Find absolute Python imports in the same cached snapshot."""
        matches = []
        for path in sorted(self.indexed_files):
            if not path.endswith((".py", ".pyi")):
                continue
            if path not in self._imports:
                self._imports[path] = python_import_lines(self.indexed_files[path])
            matches.extend(SymbolHit(path, line) for line in self._imports[path].get(module, ()))
        return matches

    def test_references(self, name: str) -> list[Occurrence]:
        """Syntactic references in conventionally named test files, without binding inference."""
        return [hit for hit in self._search_symbol(name, tests_only=True) if hit.kind == "reference"]
