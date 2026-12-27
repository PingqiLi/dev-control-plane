"""Tokenize Python for PG marker checks, excluding only statically identified spans."""

from __future__ import annotations

import ast
import io
import re
import tokenize

_SQLITE_CONFIG_KEY = re.compile(r"""\bpostgres_url\b(?=\s*:\s*['"]?sqlite(?:\+\w+)?://)""", re.IGNORECASE)


def _byte_to_char_col(lines: list[str], lineno: int, byte_col: int) -> int:
    if lineno < 1 or lineno > len(lines):
        return byte_col
    return len(lines[lineno - 1].encode("utf-8")[:byte_col].decode("utf-8", errors="ignore"))


def _ignored_spans(
    source: str, tree: ast.AST, pg_url_env: str,
) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    lines = source.splitlines(keepends=True)
    spans = []
    url_keys = {"postgres_url", "pg_url_env", pg_url_env.casefold()} - {""}

    def ignore(node: ast.AST) -> None:
        start = (node.lineno, _byte_to_char_col(lines, node.lineno, node.col_offset))
        end = (node.end_lineno, _byte_to_char_col(lines, node.end_lineno, node.end_col_offset))
        spans.append((start, end))

    def check_pair(key: ast.AST, value: ast.AST | None) -> None:
        if not isinstance(value, ast.Constant):
            return
        match key:
            case ast.keyword(arg=str() as name):
                if name == "postgres_url" and value.value is None:
                    ignore(key)  # Preserve the non-PG configuration keyword postgres_url=None.
                    return
            case ast.Name(id=name, ctx=ast.Store()) | ast.Constant(value=str() as name):
                pass
            case _:
                return
        if name.casefold() not in url_keys or not isinstance(value.value, str):
            return
        literal = value.value.casefold()
        if literal == "unused" or literal.startswith(("unused-", "unused_")):
            ignore(key)
            if not isinstance(key, ast.keyword):
                ignore(value)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                value = node.body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    ignore(value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                check_pair(key, value)
        elif isinstance(node, ast.keyword):
            check_pair(node, node.value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            for target in targets:
                check_pair(target.slice if isinstance(target, ast.Subscript) else target, node.value)
        elif isinstance(node, ast.Call) and len(node.args) == 2 and not node.keywords:
            func = node.func
            match func:
                case ast.Attribute(attr="setenv") | ast.Name(id="setenv"):
                    check_pair(*node.args)
    return spans


def _extract_code_tokens(
    source: str,
    tree: ast.AST,
    pg_url_env: str,
) -> list[tuple[int, str]] | None:
    """Tokenize `source` for PG marker checks while retaining runtime strings."""
    ignored = _ignored_spans(source, tree, pg_url_env)
    tokens: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type in (
                tokenize.COMMENT,
                tokenize.NL,
                tokenize.NEWLINE,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.ENCODING,
                tokenize.ENDMARKER,
            ):
                continue
            if any(start <= tok.start and tok.end <= end for start, end in ignored):
                continue
            # Embedded SQLite configs are strings. A Python annotation must never hide a write.
            text = _SQLITE_CONFIG_KEY.sub("", tok.string) if tok.type == tokenize.STRING else tok.string
            tokens.append((tok.start[0], text))
    except (tokenize.TokenError, IndentationError, ValueError):
        return None
    return tokens
