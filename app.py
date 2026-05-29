#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import uuid
from dataclasses import dataclass
from fnmatch import fnmatch
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


SERVER_NAME = "mcp-fs-http"
SERVER_VERSION = "0.2.1"
CURRENT_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

DEFAULT_LIST_LIMIT = 100
HARD_LIST_LIMIT = 500
DEFAULT_READ_MAX_CHARS = 12000
HARD_READ_MAX_CHARS = 32000
DEFAULT_SEARCH_MAX_MATCHES = 20
HARD_SEARCH_MAX_MATCHES = 100
DEFAULT_SEARCH_MAX_CHARS = 12000
HARD_SEARCH_MAX_CHARS = 32000
DEFAULT_TREE_LIMIT = 200
HARD_TREE_LIMIT = 1000
DEFAULT_WRITE_MAX_CHARS = 120000
HARD_WRITE_MAX_CHARS = 500000
DEFAULT_COMMAND_TIMEOUT = 10
HARD_COMMAND_TIMEOUT = 60
DEFAULT_COMMAND_MAX_CHARS = 12000
HARD_COMMAND_MAX_CHARS = 60000
LINE_PREVIEW_LIMIT = 300
SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
}
TEXT_ENCODINGS = ("utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "gb18030")
BLOCKED_COMMANDS = {"rm"}


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Any | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class TextDocument:
    path: Path
    text: str
    encoding: str
    newline: str
    exists: bool


def clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise JsonRpcError(-32602, f"参数必须是整数: {value!r}") from exc
    if number < minimum:
        raise JsonRpcError(-32602, f"参数不能小于 {minimum}: {number}")
    return min(number, maximum)


def ensure_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise JsonRpcError(-32602, f"参数必须是布尔值: {value!r}")


def truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def split_text(text: str) -> tuple[list[str], bool]:
    if not text:
        return [], False
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    has_final_newline = normalized.endswith("\n")
    parts = normalized.split("\n")
    if has_final_newline:
        parts = parts[:-1]
    return parts, has_final_newline


def join_text(lines: list[str], newline: str, has_final_newline: bool) -> str:
    if not lines:
        return ""
    content = newline.join(lines)
    if has_final_newline:
        content += newline
    return content


def detect_newline(data: bytes) -> str:
    if b"\r\n" in data:
        return "\r\n"
    if b"\r" in data:
        return "\r"
    return "\n"


def looks_like_binary(data: bytes) -> bool:
    if not data:
        return False
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    if b"\x00" in data:
        return True
    suspicious = 0
    for byte in data[:8192]:
        if byte < 32 and byte not in (9, 10, 13, 12, 8):
            suspicious += 1
    return suspicious / min(len(data), 8192) > 0.30


def decode_text(data: bytes) -> tuple[str, str]:
    for encoding in TEXT_ENCODINGS:
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise JsonRpcError(-32010, "只允许读取文本文件，当前文件编码无法识别")


def format_size(size: int) -> str:
    units = ("B", "KB", "MB", "GB")
    amount = float(size)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(amount)}{unit}"
            return f"{amount:.1f}{unit}"
        amount /= 1024
    return f"{size}B"


def make_text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


class FileWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def resolve_path(self, raw_path: str, allow_missing: bool = False) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise JsonRpcError(-32602, "path 不能为空")
        candidate = Path(raw_path)
        if candidate.is_absolute():
            target = candidate.resolve(strict=False)
        else:
            target = (self.root / candidate).resolve(strict=False)
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise JsonRpcError(-32002, "路径越界，只允许访问服务根目录内的文件") from exc
        if not allow_missing and not target.exists():
            raise JsonRpcError(-32004, f"路径不存在: {raw_path}")
        return target

    def relative_display(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.root)
        except ValueError:
            return str(path)
        rel_text = rel.as_posix()
        return rel_text or "."

    def read_document(self, raw_path: str, allow_missing: bool = False) -> TextDocument:
        path = self.resolve_path(raw_path, allow_missing=allow_missing)
        if not path.exists():
            return TextDocument(path=path, text="", encoding="utf-8", newline="\n", exists=False)
        if path.is_dir():
            raise JsonRpcError(-32005, f"目标是目录，不是文件: {raw_path}")
        data = path.read_bytes()
        if looks_like_binary(data):
            raise JsonRpcError(-32010, f"禁止读取二进制文件: {raw_path}")
        text, encoding = decode_text(data)
        return TextDocument(
            path=path,
            text=text,
            encoding=encoding,
            newline=detect_newline(data),
            exists=True,
        )

    def write_document(self, doc: TextDocument, lines: list[str], has_final_newline: bool) -> None:
        doc.path.parent.mkdir(parents=True, exist_ok=True)
        text = join_text(lines, doc.newline, has_final_newline)
        doc.path.write_text(text, encoding=doc.encoding)

    def is_text_file(self, path: Path) -> bool:
        if not path.is_file():
            return False
        try:
            data = path.read_bytes()
            if looks_like_binary(data):
                return False
            decode_text(data)
        except (OSError, JsonRpcError):
            return False
        return True

    def iter_paths(self, root: Path, include_hidden: bool) -> Any:
        for current_root, dirnames, filenames in os.walk(root):
            current = Path(current_root)
            dirnames[:] = [
                name
                for name in dirnames
                if (include_hidden or not name.startswith("."))
                and name not in SKIP_DIR_NAMES
            ]
            dirnames.sort(key=str.lower)
            filenames.sort(key=str.lower)
            yield current, dirnames, filenames

    def tool_list_dir(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", "."))
        include_hidden = ensure_bool(arguments.get("include_hidden"), default=False)
        offset = clamp_int(arguments.get("offset"), default=0, minimum=0, maximum=100000)
        limit = clamp_int(arguments.get("limit"), default=DEFAULT_LIST_LIMIT, minimum=1, maximum=HARD_LIST_LIMIT)
        target = self.resolve_path(raw_path)
        if not target.is_dir():
            raise JsonRpcError(-32005, f"目标不是目录: {raw_path}")

        entries: list[Path] = []
        for child in sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
            if not include_hidden and child.name.startswith("."):
                continue
            entries.append(child)

        page = entries[offset : offset + limit]
        lines = [
            f"path: {self.relative_display(target)}",
            f"total: {len(entries)}",
            f"offset: {offset}",
            f"limit: {limit}",
        ]
        if offset + limit < len(entries):
            lines.append(f"next_offset: {offset + limit}")
        lines.append("")

        for entry in page:
            rel = self.relative_display(entry)
            if entry.is_dir():
                lines.append(f"D {rel}/")
            elif entry.is_file():
                lines.append(f"F {rel} ({format_size(entry.stat().st_size)})")
            else:
                lines.append(f"O {rel}")
        return make_text_result("\n".join(lines))

    def tool_stat_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        target = self.resolve_path(raw_path)
        stat_result = target.stat()
        kind = "dir" if target.is_dir() else "file" if target.is_file() else "other"
        lines = [
            f"path: {self.relative_display(target)}",
            f"type: {kind}",
            f"size: {stat_result.st_size}",
            f"size_human: {format_size(stat_result.st_size)}",
            f"mtime: {int(stat_result.st_mtime)}",
        ]
        if target.is_file():
            text_status = "yes" if self.is_text_file(target) else "no"
            lines.append(f"text_file: {text_status}")
        return make_text_result("\n".join(lines))

    def tool_tree(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_root = str(arguments.get("root", "."))
        max_depth = clamp_int(arguments.get("max_depth"), default=2, minimum=0, maximum=8)
        limit = clamp_int(arguments.get("limit"), default=DEFAULT_TREE_LIMIT, minimum=1, maximum=HARD_TREE_LIMIT)
        include_hidden = ensure_bool(arguments.get("include_hidden"), default=False)
        root = self.resolve_path(raw_root)
        if not root.is_dir():
            raise JsonRpcError(-32005, f"root 不是目录: {raw_root}")

        lines = [f"{self.relative_display(root)}/"]
        count = 0
        truncated = False
        for current, dirnames, filenames in self.iter_paths(root, include_hidden):
            rel = current.relative_to(root)
            depth = 0 if rel == Path(".") else len(rel.parts)
            if depth >= max_depth:
                dirnames[:] = []
            if depth > max_depth:
                continue
            prefix = "  " * depth
            entries = [(name, True) for name in dirnames] + [(name, False) for name in filenames]
            for name, is_dir in entries:
                if count >= limit:
                    truncated = True
                    break
                suffix = "/" if is_dir else ""
                lines.append(f"{prefix}- {name}{suffix}")
                count += 1
            if truncated:
                break
        if truncated:
            lines.append("truncated: true")
        return make_text_result("\n".join(lines))

    def tool_read_lines(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        start_line = clamp_int(arguments.get("start_line"), default=1, minimum=1, maximum=10**9)
        end_line = clamp_int(arguments.get("end_line"), default=start_line, minimum=start_line, maximum=10**9)
        max_chars = clamp_int(
            arguments.get("max_chars"),
            default=DEFAULT_READ_MAX_CHARS,
            minimum=200,
            maximum=HARD_READ_MAX_CHARS,
        )
        doc = self.read_document(raw_path)
        lines, _ = split_text(doc.text)
        total_lines = len(lines)
        if total_lines == 0:
            return make_text_result(
                "\n".join(
                    [
                        f"path: {self.relative_display(doc.path)}",
                        "total_lines: 0",
                        "内容为空",
                    ]
                )
            )
        if start_line > total_lines:
            raise JsonRpcError(-32602, f"start_line 超出范围，文件只有 {total_lines} 行")
        actual_end = min(end_line, total_lines)
        selected = lines[start_line - 1 : actual_end]

        body: list[str] = [
            f"path: {self.relative_display(doc.path)}",
            f"range: {start_line}-{actual_end}",
            f"total_lines: {total_lines}",
            "",
        ]
        body_length = sum(len(line) + 1 for line in body)
        truncated = False
        last_line = start_line - 1
        for index, line_text in enumerate(selected, start=start_line):
            rendered = f"{index}: {line_text}"
            if body_length + len(rendered) + 1 > max_chars:
                truncated = True
                break
            body.append(rendered)
            body_length += len(rendered) + 1
            last_line = index
        if truncated:
            body.append("")
            body.append(f"truncated: true")
            body.append(f"last_line_returned: {last_line}")
        return make_text_result("\n".join(body))

    def tool_read_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        max_chars = clamp_int(
            arguments.get("max_chars"),
            default=DEFAULT_READ_MAX_CHARS,
            minimum=200,
            maximum=HARD_READ_MAX_CHARS,
        )
        doc = self.read_document(raw_path)
        lines, _ = split_text(doc.text)
        text = truncate_text(doc.text, max_chars)
        header = [
            f"path: {self.relative_display(doc.path)}",
            f"total_lines: {len(lines)}",
            f"total_chars: {len(doc.text)}",
            f"encoding: {doc.encoding}",
            "",
        ]
        if len(text) < len(doc.text):
            return make_text_result("\n".join(header) + text + "\n\ntruncated: true")
        return make_text_result("\n".join(header) + text)

    def tool_write_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        text = arguments.get("text")
        create_parents = ensure_bool(arguments.get("create_parents"), default=True)
        if not isinstance(text, str):
            raise JsonRpcError(-32602, "text 必须是字符串")
        if len(text) > HARD_WRITE_MAX_CHARS:
            raise JsonRpcError(-32602, f"text 太大，最多 {HARD_WRITE_MAX_CHARS} 字符")
        if len(text) > DEFAULT_WRITE_MAX_CHARS:
            raise JsonRpcError(-32602, f"text 超过默认上限 {DEFAULT_WRITE_MAX_CHARS} 字符，请拆成按行写入")

        doc = self.read_document(raw_path, allow_missing=True)
        if not create_parents and not doc.path.parent.exists():
            raise JsonRpcError(-32004, "父目录不存在")
        doc.path.parent.mkdir(parents=True, exist_ok=True)
        doc.path.write_text(text, encoding=doc.encoding)
        lines, _ = split_text(text)
        return make_text_result(
            "\n".join(
                [
                    f"path: {self.relative_display(doc.path)}",
                    f"written_chars: {len(text)}",
                    f"written_lines: {len(lines)}",
                    f"encoding: {doc.encoding}",
                ]
            )
        )

    def tool_replace_lines(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        start_line = clamp_int(arguments.get("start_line"), default=1, minimum=1, maximum=10**9)
        end_line = clamp_int(arguments.get("end_line"), default=start_line, minimum=start_line, maximum=10**9)
        new_text = arguments.get("text")
        if not isinstance(new_text, str):
            raise JsonRpcError(-32602, "text 必须是字符串")

        doc = self.read_document(raw_path, allow_missing=True)
        current_lines, current_final_newline = split_text(doc.text)
        replacement_lines, replacement_final_newline = split_text(new_text)

        if not doc.exists or not current_lines:
            if start_line != 1 or end_line != 1:
                raise JsonRpcError(-32602, "新文件或空文件只能替换 1-1 行")
            updated_lines = replacement_lines
            final_newline = replacement_final_newline
            original_total = len(current_lines)
        else:
            original_total = len(current_lines)
            if start_line > original_total or end_line > original_total:
                raise JsonRpcError(-32602, f"行号超出范围，文件只有 {original_total} 行")
            before = current_lines[: start_line - 1]
            after = current_lines[end_line:]
            updated_lines = before + replacement_lines + after
            touches_eof = not after
            if touches_eof and replacement_lines:
                final_newline = replacement_final_newline or current_final_newline
            elif touches_eof:
                final_newline = bool(updated_lines) and current_final_newline
            else:
                final_newline = current_final_newline

        doc.exists = True
        self.write_document(doc, updated_lines, final_newline)

        summary = [
            f"path: {self.relative_display(doc.path)}",
            f"replaced: {start_line}-{end_line}",
            f"before_lines: {original_total}",
            f"after_lines: {len(updated_lines)}",
            f"inserted_lines: {len(replacement_lines)}",
        ]
        return make_text_result("\n".join(summary))

    def tool_insert_lines(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        line = clamp_int(arguments.get("line"), default=1, minimum=1, maximum=10**9)
        text = arguments.get("text")
        if not isinstance(text, str):
            raise JsonRpcError(-32602, "text 必须是字符串")
        doc = self.read_document(raw_path, allow_missing=True)
        current_lines, current_final_newline = split_text(doc.text)
        insert_lines, insert_final_newline = split_text(text)
        if not doc.exists or not current_lines:
            if line != 1:
                raise JsonRpcError(-32602, "新文件或空文件只能在第 1 行插入")
            updated_lines = insert_lines
            final_newline = insert_final_newline
        else:
            if line > len(current_lines) + 1:
                raise JsonRpcError(-32602, f"line 超出范围，最多 {len(current_lines) + 1}")
            updated_lines = current_lines[: line - 1] + insert_lines + current_lines[line - 1 :]
            final_newline = current_final_newline
            if line == len(current_lines) + 1 and insert_final_newline:
                final_newline = True
        doc.exists = True
        self.write_document(doc, updated_lines, final_newline)
        return make_text_result(
            "\n".join(
                [
                    f"path: {self.relative_display(doc.path)}",
                    f"insert_at: {line}",
                    f"inserted_lines: {len(insert_lines)}",
                    f"after_lines: {len(updated_lines)}",
                ]
            )
        )

    def tool_delete_lines(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        start_line = clamp_int(arguments.get("start_line"), default=1, minimum=1, maximum=10**9)
        end_line = clamp_int(arguments.get("end_line"), default=start_line, minimum=start_line, maximum=10**9)
        doc = self.read_document(raw_path)
        current_lines, current_final_newline = split_text(doc.text)
        if not current_lines:
            raise JsonRpcError(-32602, "文件为空，没有可删除行")
        if start_line > len(current_lines) or end_line > len(current_lines):
            raise JsonRpcError(-32602, f"行号超出范围，文件只有 {len(current_lines)} 行")
        updated_lines = current_lines[: start_line - 1] + current_lines[end_line:]
        final_newline = bool(updated_lines) and current_final_newline
        self.write_document(doc, updated_lines, final_newline)
        return make_text_result(
            "\n".join(
                [
                    f"path: {self.relative_display(doc.path)}",
                    f"deleted: {start_line}-{end_line}",
                    f"before_lines: {len(current_lines)}",
                    f"after_lines: {len(updated_lines)}",
                ]
            )
        )

    def tool_append_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        text = arguments.get("text")
        if not isinstance(text, str):
            raise JsonRpcError(-32602, "text 必须是字符串")

        doc = self.read_document(raw_path, allow_missing=True)
        doc.path.parent.mkdir(parents=True, exist_ok=True)
        encoding = doc.encoding if doc.exists else "utf-8"
        with doc.path.open("a", encoding=encoding) as handle:
            handle.write(text)

        line_count = text.count("\n")
        if text and not text.endswith(("\n", "\r")):
            line_count += 1
        summary = [
            f"path: {self.relative_display(doc.path)}",
            f"appended_chars: {len(text)}",
            f"appended_lines_estimate: {line_count}",
        ]
        return make_text_result("\n".join(summary))

    def tool_count_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(arguments.get("path", ""))
        doc = self.read_document(raw_path)
        lines, _ = split_text(doc.text)
        words = len(doc.text.split())
        return make_text_result(
            "\n".join(
                [
                    f"path: {self.relative_display(doc.path)}",
                    f"lines: {len(lines)}",
                    f"chars: {len(doc.text)}",
                    f"words: {words}",
                    f"encoding: {doc.encoding}",
                ]
            )
        )

    def tool_search_names(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_root = str(arguments.get("root", "."))
        pattern = arguments.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            raise JsonRpcError(-32602, "pattern 不能为空")
        kind = str(arguments.get("kind", "any")).lower()
        if kind not in {"any", "file", "dir"}:
            raise JsonRpcError(-32602, "kind 只能是 any / file / dir")
        include_hidden = ensure_bool(arguments.get("include_hidden"), default=False)
        ignore_case = ensure_bool(arguments.get("ignore_case"), default=True)
        max_results = clamp_int(arguments.get("max_results"), default=50, minimum=1, maximum=200)

        root = self.resolve_path(raw_root)
        if not root.is_dir():
            raise JsonRpcError(-32005, f"root 不是目录: {raw_root}")

        matches: list[str] = []
        pattern_cmp = pattern.lower() if ignore_case else pattern
        for current, dirnames, filenames in self.iter_paths(root, include_hidden):
            if kind in {"any", "dir"}:
                for dirname in dirnames:
                    name_cmp = dirname.lower() if ignore_case else dirname
                    if pattern_cmp in name_cmp:
                        rel = self.relative_display(current / dirname)
                        matches.append(f"D {rel}/")
                        if len(matches) >= max_results:
                            break
                if len(matches) >= max_results:
                    break
            if kind in {"any", "file"}:
                for filename in filenames:
                    name_cmp = filename.lower() if ignore_case else filename
                    if pattern_cmp in name_cmp:
                        rel = self.relative_display(current / filename)
                        matches.append(f"F {rel}")
                        if len(matches) >= max_results:
                            break
                if len(matches) >= max_results:
                    break

        lines = [
            f"root: {self.relative_display(root)}",
            f"pattern: {pattern}",
            f"kind: {kind}",
            f"results: {len(matches)}",
            "",
        ]
        lines.extend(matches or ["无结果"])
        return make_text_result("\n".join(lines))

    def tool_search_content(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_root = str(arguments.get("root", "."))
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise JsonRpcError(-32602, "query 不能为空")
        glob_pattern = str(arguments.get("glob", "*"))
        include_hidden = ensure_bool(arguments.get("include_hidden"), default=False)
        ignore_case = ensure_bool(arguments.get("ignore_case"), default=True)
        context_lines = clamp_int(arguments.get("context_lines"), default=0, minimum=0, maximum=3)
        max_matches = clamp_int(
            arguments.get("max_matches"),
            default=DEFAULT_SEARCH_MAX_MATCHES,
            minimum=1,
            maximum=HARD_SEARCH_MAX_MATCHES,
        )
        max_chars = clamp_int(
            arguments.get("max_chars"),
            default=DEFAULT_SEARCH_MAX_CHARS,
            minimum=200,
            maximum=HARD_SEARCH_MAX_CHARS,
        )

        root = self.resolve_path(raw_root)
        if not root.is_dir():
            raise JsonRpcError(-32005, f"root 不是目录: {raw_root}")

        query_cmp = query.lower() if ignore_case else query
        result_lines = [
            f"root: {self.relative_display(root)}",
            f"query: {query}",
            f"glob: {glob_pattern}",
            f"context_lines: {context_lines}",
            "",
        ]
        total_length = sum(len(line) + 1 for line in result_lines)
        matches = 0
        truncated = False

        for current, _, filenames in self.iter_paths(root, include_hidden):
            for filename in filenames:
                candidate = current / filename
                rel = self.relative_display(candidate)
                if not self._match_glob(rel, filename, glob_pattern):
                    continue
                try:
                    doc = self.read_document(rel)
                except JsonRpcError:
                    continue
                lines, _ = split_text(doc.text)
                for index, line_text in enumerate(lines, start=1):
                    haystack = line_text.lower() if ignore_case else line_text
                    if query_cmp not in haystack:
                        continue
                    block = self._render_search_block(rel, lines, index, context_lines)
                    block = truncate_text(block, LINE_PREVIEW_LIMIT * (context_lines * 2 + 1) + 80)
                    if total_length + len(block) + 2 > max_chars:
                        truncated = True
                        break
                    result_lines.append(block)
                    result_lines.append("")
                    total_length += len(block) + 2
                    matches += 1
                    if matches >= max_matches:
                        truncated = True
                        break
                if truncated:
                    break
            if truncated:
                break

        if matches == 0:
            result_lines.append("无结果")
        else:
            result_lines.insert(4, f"matches: {matches}")
        if truncated:
            result_lines.append("truncated: true")
        return make_text_result("\n".join(result_lines))

    def _match_glob(self, rel_path: str, filename: str, pattern: str) -> bool:
        if pattern in {"", "*"}:
            return True
        return fnmatch(rel_path, pattern) or fnmatch(filename, pattern)

    def _render_search_block(
        self,
        rel_path: str,
        lines: list[str],
        match_line: int,
        context_lines: int,
    ) -> str:
        if context_lines <= 0:
            preview = truncate_text(lines[match_line - 1], LINE_PREVIEW_LIMIT)
            return f"{rel_path}:{match_line}: {preview}"
        start = max(1, match_line - context_lines)
        end = min(len(lines), match_line + context_lines)
        block = [f"{rel_path}:{match_line}"]
        for number in range(start, end + 1):
            marker = ">" if number == match_line else " "
            preview = truncate_text(lines[number - 1], LINE_PREVIEW_LIMIT)
            block.append(f"{marker} {number}: {preview}")
        return "\n".join(block)


class CommandRunner:
    def __init__(self, workspace: FileWorkspace) -> None:
        self.workspace = workspace

    def tool_run_command(self, arguments: dict[str, Any]) -> dict[str, Any]:
        argv = self._parse_command(arguments)
        cwd = self.workspace.resolve_path(str(arguments.get("cwd", ".")))
        if not cwd.is_dir():
            raise JsonRpcError(-32005, "cwd 必须是目录")
        timeout = clamp_int(
            arguments.get("timeout"),
            default=DEFAULT_COMMAND_TIMEOUT,
            minimum=1,
            maximum=HARD_COMMAND_TIMEOUT,
        )
        max_chars = clamp_int(
            arguments.get("max_chars"),
            default=DEFAULT_COMMAND_MAX_CHARS,
            minimum=200,
            maximum=HARD_COMMAND_MAX_CHARS,
        )
        self._validate_command(argv)

        try:
            completed = subprocess.run(
                argv,
                cwd=str(cwd),
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=self._safe_env(),
            )
            timed_out = False
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            return_code = completed.returncode
        except FileNotFoundError as exc:
            raise JsonRpcError(-32020, f"命令不存在: {argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            return_code = 124
            stdout = self._decode_process_text(exc.stdout)
            stderr = self._decode_process_text(exc.stderr)

        combined = self._render_command_output(argv, cwd, return_code, timed_out, stdout, stderr, max_chars)
        return make_text_result(combined, is_error=(return_code != 0 or timed_out))

    def _parse_command(self, arguments: dict[str, Any]) -> list[str]:
        command = arguments.get("command")
        if isinstance(command, list):
            argv = [str(item) for item in command]
        elif isinstance(command, str):
            argv = shlex.split(command)
        else:
            raise JsonRpcError(-32602, "command 必须是字符串或字符串数组")
        if not argv:
            raise JsonRpcError(-32602, "command 不能为空")
        return argv

    def _validate_command(self, argv: list[str]) -> None:
        executable = Path(argv[0]).name
        if executable in BLOCKED_COMMANDS:
            raise JsonRpcError(-32021, f"命令被黑名单拦截: {argv[0]}")

    def _safe_env(self) -> dict[str, str]:
        env = {
            "HOME": str(self.workspace.root),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
            "PATH": os.environ.get("PATH", ""),
            "TERM": "dumb",
        }
        return env

    def _decode_process_text(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(value)

    def _render_command_output(
        self,
        argv: list[str],
        cwd: Path,
        return_code: int,
        timed_out: bool,
        stdout: str,
        stderr: str,
        max_chars: int,
    ) -> str:
        header = [
            f"cwd: {self.workspace.relative_display(cwd)}",
            f"command: {shlex.join(argv)}",
            f"return_code: {return_code}",
        ]
        if timed_out:
            header.append("timed_out: true")
        body = "\n".join(
            [
                "\n".join(header),
                "",
                "[stdout]",
                stdout.rstrip(),
                "",
                "[stderr]",
                stderr.rstrip(),
            ]
        )
        if len(body) > max_chars:
            return truncate_text(body, max_chars) + "\ntruncated: true"
        return body


class McpServer:
    def __init__(self, workspace: FileWorkspace) -> None:
        self.workspace = workspace
        self.command_runner = CommandRunner(workspace)
        self.tools = {
            "list_dir": workspace.tool_list_dir,
            "stat_path": workspace.tool_stat_path,
            "tree": workspace.tool_tree,
            "read_lines": workspace.tool_read_lines,
            "read_text": workspace.tool_read_text,
            "write_text": workspace.tool_write_text,
            "replace_lines": workspace.tool_replace_lines,
            "insert_lines": workspace.tool_insert_lines,
            "delete_lines": workspace.tool_delete_lines,
            "append_text": workspace.tool_append_text,
            "count_text": workspace.tool_count_text,
            "search_names": workspace.tool_search_names,
            "search_content": workspace.tool_search_content,
            "run_command": self.command_runner.tool_run_command,
        }

    def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if requested not in SUPPORTED_PROTOCOL_VERSIONS:
            raise JsonRpcError(
                -32602,
                f"不支持的 protocolVersion: {requested}",
                {"supported": list(SUPPORTED_PROTOCOL_VERSIONS)},
            )
        return {
            "protocolVersion": requested,
            "capabilities": {
                "tools": {
                    "listChanged": False,
                }
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
            "instructions": (
                f"根目录是 {self.workspace.root} 。"
                "只允许文本文件；优先用 tree、list_dir、read_lines、search_content，避免整文件读取。"
                "run_command 只黑名单 rm，其他命令由调用方自己控制风险。"
            ),
        }

    def list_tools(self) -> dict[str, Any]:
        return {"tools": self._tool_definitions()}

    def call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise JsonRpcError(-32602, "tools/call 缺少 name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise JsonRpcError(-32602, "arguments 必须是对象")
        handler = self.tools.get(name)
        if handler is None:
            return make_text_result(f"未知工具: {name}", is_error=True)
        try:
            return handler(arguments)
        except JsonRpcError as exc:
            return make_text_result(exc.message, is_error=True)

    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        jsonrpc = request.get("jsonrpc")
        if jsonrpc != "2.0":
            raise JsonRpcError(-32600, "只支持 JSON-RPC 2.0")
        method = request.get("method")
        if not isinstance(method, str) or not method:
            raise JsonRpcError(-32600, "缺少 method")
        params = request.get("params") or {}
        if not isinstance(params, dict):
            raise JsonRpcError(-32602, "params 必须是对象")

        if method == "initialize":
            return self.initialize(params)
        if method == "notifications/initialized":
            return {}
        if method == "ping":
            return {}
        if method == "tools/list":
            return self.list_tools()
        if method == "tools/call":
            return self.call_tool(params)
        raise JsonRpcError(-32601, f"未知方法: {method}")

    def _tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "list_dir",
                "description": "分页列目录，先看结构再读文件。",
                "annotations": {"title": "列目录", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "目录路径，默认 ."},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": HARD_LIST_LIMIT},
                        "include_hidden": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "stat_path",
                "description": "查看路径类型、大小、mtime 和是否文本文件。",
                "annotations": {"title": "路径信息", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "tree",
                "description": "按深度输出目录树，适合快速了解项目结构。",
                "annotations": {"title": "目录树", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "root": {"type": "string"},
                        "max_depth": {"type": "integer", "minimum": 0, "maximum": 8},
                        "limit": {"type": "integer", "minimum": 1, "maximum": HARD_TREE_LIMIT},
                        "include_hidden": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "read_lines",
                "description": "按行号读取文本文件，避免整文件返回。",
                "annotations": {"title": "按行读取", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                        "max_chars": {"type": "integer", "minimum": 200, "maximum": HARD_READ_MAX_CHARS},
                    },
                    "required": ["path", "start_line", "end_line"],
                },
            },
            {
                "name": "read_text",
                "description": "读取小段文本文件内容，带字符上限；大文件优先用 read_lines。",
                "annotations": {"title": "读取文本", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_chars": {"type": "integer", "minimum": 200, "maximum": HARD_READ_MAX_CHARS},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "write_text",
                "description": "覆盖写入文本文件；大内容建议分段写。",
                "annotations": {
                    "title": "覆盖写文本",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "idempotentHint": True,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "text": {"type": "string"},
                        "create_parents": {"type": "boolean"},
                    },
                    "required": ["path", "text"],
                },
            },
            {
                "name": "replace_lines",
                "description": "按行区间替换文本。新文件或空文件只允许替换 1-1。",
                "annotations": {
                    "title": "替换行",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                        "text": {"type": "string"},
                    },
                    "required": ["path", "start_line", "end_line", "text"],
                },
            },
            {
                "name": "insert_lines",
                "description": "在指定行前插入文本行；line=1 表示插入到文件开头。",
                "annotations": {
                    "title": "插入行",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "line": {"type": "integer", "minimum": 1},
                        "text": {"type": "string"},
                    },
                    "required": ["path", "line", "text"],
                },
            },
            {
                "name": "delete_lines",
                "description": "删除指定闭区间行号。",
                "annotations": {
                    "title": "删除行",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                    },
                    "required": ["path", "start_line", "end_line"],
                },
            },
            {
                "name": "append_text",
                "description": "向文本文件末尾追加内容；文件不存在会创建。",
                "annotations": {
                    "title": "追加文本",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "text": {"type": "string"},
                    },
                    "required": ["path", "text"],
                },
            },
            {
                "name": "count_text",
                "description": "统计文本文件行数、字符数、词数和编码。",
                "annotations": {"title": "文本统计", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "search_names",
                "description": "递归搜目录里的文件名或目录名。",
                "annotations": {"title": "搜文件名", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "root": {"type": "string"},
                        "pattern": {"type": "string"},
                        "kind": {"type": "string", "enum": ["any", "file", "dir"]},
                        "ignore_case": {"type": "boolean"},
                        "include_hidden": {"type": "boolean"},
                        "max_results": {"type": "integer", "minimum": 1, "maximum": 200},
                    },
                    "required": ["pattern"],
                },
            },
            {
                "name": "search_content",
                "description": "递归搜文本文件内容，只回匹配片段和行号。",
                "annotations": {"title": "搜文件内容", "readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "root": {"type": "string"},
                        "query": {"type": "string"},
                        "glob": {"type": "string", "description": "如 *.py 或 src/*"},
                        "ignore_case": {"type": "boolean"},
                        "include_hidden": {"type": "boolean"},
                        "context_lines": {"type": "integer", "minimum": 0, "maximum": 3},
                        "max_matches": {"type": "integer", "minimum": 1, "maximum": HARD_SEARCH_MAX_MATCHES},
                        "max_chars": {
                            "type": "integer",
                            "minimum": 200,
                            "maximum": HARD_SEARCH_MAX_CHARS,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "run_command",
                "description": "执行命令。命令可用字符串或数组传入，只黑名单 rm，输出带上限和超时。",
                "annotations": {
                    "title": "执行命令",
                    "readOnlyHint": False,
                    "destructiveHint": True,
                    "openWorldHint": True,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "oneOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}},
                            ]
                        },
                        "cwd": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": HARD_COMMAND_TIMEOUT},
                        "max_chars": {
                            "type": "integer",
                            "minimum": 200,
                            "maximum": HARD_COMMAND_MAX_CHARS,
                        },
                    },
                    "required": ["command"],
                },
            },
        ]


class HttpHandler(BaseHTTPRequestHandler):
    server_version = f"{SERVER_NAME}/{SERVER_VERSION}"

    @property
    def mcp(self) -> McpServer:
        return self.server.mcp_server  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_common_headers("application/json")
        self.end_headers()

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path not in {"/", "/mcp"}:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        session_id = self.headers.get("Mcp-Session-Id")
        if session_id:
            self.server.mcp_sessions.discard(session_id)  # type: ignore[attr-defined]
        self.send_response(HTTPStatus.OK)
        self._send_common_headers("application/json")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "server": SERVER_NAME,
                    "version": SERVER_VERSION,
                    "protocolVersion": CURRENT_PROTOCOL_VERSION,
                    "root": str(self.mcp.workspace.root),
                },
            )
            return
        if path == "/mcp" and self._accepts_sse():
            self._send_sse_event(
                HTTPStatus.OK,
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )
            return
        if path in {"/", "/mcp"}:
            self._send_json(
                HTTPStatus.OK,
                {
                    "server": SERVER_NAME,
                    "version": SERVER_VERSION,
                    "endpoint": "/mcp",
                    "transport": "streamable-http",
                    "methods": ["GET", "POST", "DELETE"],
                    "protocolVersion": CURRENT_PROTOCOL_VERSION,
                    "root": str(self.mcp.workspace.root),
                },
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path not in {"/", "/mcp"}:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._accepts_json() and not self._accepts_sse():
            self._send_json(
                HTTPStatus.NOT_ACCEPTABLE,
                {"error": "Accept 必须包含 application/json 或 text/event-stream"},
            )
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                self._jsonrpc_error(None, -32700, "JSON 解析失败"),
            )
            return

        if isinstance(payload, list):
            if not payload:
                self._send_json(HTTPStatus.BAD_REQUEST, self._jsonrpc_error(None, -32600, "空批量请求"))
                return
            responses: list[dict[str, Any]] = []
            for item in payload:
                response = self._handle_one(item)
                if response is not None:
                    responses.append(response)
            if not responses:
                self._send_empty_accepted()
                return
            self._send_mcp_response(responses)
            return

        response = self._handle_one(payload)
        if response is None:
            self._send_empty_accepted()
            return
        self._send_mcp_response(response)

    def _handle_one(self, item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return self._jsonrpc_error(None, -32600, "请求必须是对象")
        request_id = item.get("id")
        is_notification = "id" not in item
        try:
            result = self.mcp.handle(item)
        except JsonRpcError as exc:
            if is_notification:
                return None
            return self._jsonrpc_error(request_id, exc.code, exc.message, exc.data)
        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }

    def _jsonrpc_error(
        self,
        request_id: Any,
        code: int,
        message: str,
        data: Any | None = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    def _send_common_headers(self, content_type: str) -> None:
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, Last-Event-ID")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("MCP-Protocol-Version", CURRENT_PROTOCOL_VERSION)
        self.send_header("Mcp-Session-Id", self._session_id())

    def _session_id(self) -> str:
        incoming = self.headers.get("Mcp-Session-Id")
        sessions = self.server.mcp_sessions  # type: ignore[attr-defined]
        if incoming:
            sessions.add(incoming)
            return incoming
        created = uuid.uuid4().hex
        sessions.add(created)
        return created

    def _accepts_json(self) -> bool:
        accept = self.headers.get("Accept", "")
        return not accept or "*/*" in accept or "application/json" in accept

    def _accepts_sse(self) -> bool:
        accept = self.headers.get("Accept", "")
        return "text/event-stream" in accept

    def _send_empty_accepted(self) -> None:
        self.send_response(HTTPStatus.ACCEPTED)
        self._send_common_headers("application/json")
        self.end_headers()

    def _send_mcp_response(self, payload: Any) -> None:
        if self._accepts_sse():
            self._send_sse_event(HTTPStatus.OK, payload)
            return
        self._send_json(HTTPStatus.OK, payload)

    def _send_json(self, status: HTTPStatus, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers("application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse_event(self, status: HTTPStatus, payload: Any) -> None:
        body = self._format_sse(payload).encode("utf-8")
        self.send_response(status)
        self._send_common_headers("text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _format_sse(self, payload: Any) -> str:
        event_id = uuid.uuid4().hex
        data = json.dumps(payload, ensure_ascii=False)
        return f"id: {event_id}\nevent: message\ndata: {data}\n\n"


def parse_args() -> argparse.Namespace:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="HTTP 版 MCP 文件服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8888, help="监听端口，默认 8888")
    parser.add_argument("--root", default=str(default_root), help="允许访问的根目录")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    workspace = FileWorkspace(Path(args.root))
    mcp_server = McpServer(workspace)
    httpd = ThreadingHTTPServer((args.host, args.port), HttpHandler)
    httpd.mcp_server = mcp_server  # type: ignore[attr-defined]
    httpd.mcp_sessions = set()  # type: ignore[attr-defined]
    print(
        f"{SERVER_NAME} listening on http://{args.host}:{args.port}/mcp",
        f"root={workspace.root}",
        sep=" | ",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
