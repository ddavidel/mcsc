"""Readers and writers for server configuration files."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import CommentMark
from ruamel.yaml.scalarstring import SingleQuotedScalarString
from ruamel.yaml.tokens import CommentToken

logger = logging.getLogger(__name__)


def atomic_write(path: Path, content: str | bytes) -> None:
    """Replace the content of ``path``, leaving the old file untouched on failure.

    The content goes to ``<path>.tmp`` first, renamed when complete. Text is
    written as UTF-8 with the platform's line endings. A symlink is kept: the
    file it points to is replaced.
    """
    path = Path(path).resolve()
    if isinstance(content, str):
        content = content.replace("\n", os.linesep).encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_properties(path: Path, *, errors: str = "strict") -> dict[str, str]:
    """Parse a Java ``.properties`` file (``key=value`` lines, ``#`` comments).

    ``errors`` is the :func:`open` policy for bytes that aren't valid UTF-8.
    """
    result: dict[str, str] = {}
    with open(path, encoding="utf-8", errors=errors) as file:
        for raw in file:
            line = raw.strip()
            if not line or line.startswith(("#", "!")):
                continue
            key, sep, value = line.partition("=")
            if sep:
                result[key.strip()] = value.strip()
    return result


def write_properties(path: Path, values: dict[str, Any]) -> None:
    """Write ``values`` as ``key=value`` lines, keeping the file's leading comments."""
    path = Path(path)
    header: list[str] = []
    if path.exists():
        with open(path, encoding="utf-8") as file:
            for line in file:
                if not line.startswith("#"):
                    break
                header.append(line.rstrip("\n"))
    lines = list(header)
    for key, value in values.items():
        if isinstance(value, bool):
            value = str(value).lower()
        lines.append(f"{key}={value}")
    atomic_write(path, "".join(line + "\n" for line in lines))


def append_properties(path: Path, values: dict[str, Any]) -> None:
    """Add ``key=value`` lines at the end of the file (created if missing).

    Unlike :func:`write_properties`, the existing content is left untouched.
    """
    path = Path(path)
    content = path.read_bytes() if path.exists() else b""
    newline = "\r\n" if b"\r\n" in content else "\n"
    lines = "".join(f"{key}={value}{newline}" for key, value in values.items())
    if content and not content.endswith(b"\n"):
        lines = newline + lines
    atomic_write(path, content + lines.encode("utf-8"))


def read_yaml(path: Path) -> Any:
    """Load a YAML document (``{}`` for an empty file)."""
    with open(path, encoding="utf-8") as file:
        return yaml.safe_load(file) or {}


def write_yaml(path: Path, data: Any) -> None:
    """Write ``data`` as YAML, keeping the comments and key order of the existing file.

    Only what differs from the file is changed. Comments next to removed keys
    may be lost. If the existing file can't be updated in place (e.g. it isn't
    valid YAML) it is rewritten without its comments.
    """
    path = Path(path)
    text = None
    if path.exists():
        try:
            text = _updated_yaml(path.read_text(encoding="utf-8-sig"), data)
        except Exception as e:  # noqa: BLE001 - comments are not worth failing to save
            logger.warning("Can't keep the comments of %s: %s", path, e)
    if text is None:
        text = _dump_yaml(data)
    atomic_write(path, text)


def _dump_yaml(data: Any) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _updated_yaml(text: str, data: Any) -> str:
    """``text`` changed to hold ``data``. Raises if that isn't possible."""
    old = yaml.safe_load(text)
    if _same(old, data):
        return text
    if old is None:  # only comments
        result = f"{text.rstrip()}\n{_dump_yaml(data)}"
    else:
        parser = YAML()  # round-trip: keeps comments and quotes
        parser.preserve_quotes = True
        parser.allow_duplicate_keys = True
        parser.width = 1_000_000  # never wrap long lines
        document = _merge(parser.load(text), old, data)
        buffer = io.StringIO()
        parser.dump(document, buffer)
        result = buffer.getvalue()
    # ruamel.yaml writes YAML 1.2, servers read 1.1; aliases share their values
    if not _same(yaml.safe_load(result), data):
        raise ValueError("the updated document doesn't match the data")
    return result


def _same(a: Any, b: Any) -> bool:
    """Equality that tells ``1``, ``1.0`` and ``True`` apart."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return type(a) is type(b) and a == b


def _merge(node: Any, old: Any, new: Any) -> Any:
    """Round-trip ``node`` (whose plain value is ``old``) updated to ``new``."""
    if _same(old, new):
        return node
    if isinstance(node, CommentedMap) and isinstance(old, dict) and isinstance(new, dict):
        for key in [key for key in old if key not in new]:
            del node[key]
        tail = _TailComment(node, next(reversed(node), None))
        for key, value in new.items():
            if key in old:
                node[key] = _merge(node[key], old[key], value)
            else:
                node[_to_node(key)] = _to_node(value)
        tail.move_to(next(reversed(node), None))
        return node
    if isinstance(node, CommentedSeq) and isinstance(old, list) and isinstance(new, list):
        tail = _TailComment(node, len(node) - 1)
        common = min(len(old), len(new))
        for i in range(common):
            node[i] = _merge(node[i], old[i], new[i])
        del node[common:]
        node.extend(_to_node(value) for value in new[common:])
        tail.move_to(len(node) - 1)
        return node
    return _to_node(new)


class _TailComment:
    """Comment lines after the last item of a collection.

    ruamel.yaml attaches them to that item, but they usually introduce what
    comes next: they must stay last when items are appended or removed.
    """

    def __init__(self, node: CommentedMap | CommentedSeq, key: Any) -> None:
        self.node = node
        self.key = key
        self.slot = 2 if isinstance(node, CommentedMap) else 0
        self.lines = ""
        token = self._token(key)
        if token is not None:
            self.lines = token.value[token.value.find("\n") :] if "\n" in token.value else ""

    def _token(self, key: Any) -> CommentToken | None:
        comments = self.node.ca.items.get(key)
        token = comments[self.slot] if comments and len(comments) > self.slot else None
        return token if isinstance(token, CommentToken) else None

    def move_to(self, key: Any) -> None:
        if key == self.key or key is None or key == -1 or not self.lines.strip():
            return
        old = self._token(self.key)
        if old is not None:
            old.value = old.value[: -len(self.lines)] + "\n"
        token = self._token(key)
        if token is not None:
            token.value = token.value.rstrip("\n") + self.lines
            return
        comments = self.node.ca.items.setdefault(key, [None] * 4 if self.slot else [None, None])
        comments[self.slot] = CommentToken(self.lines, CommentMark(0))


def _to_node(value: Any) -> Any:
    """``value`` with the strings YAML 1.1 would read as something else (``on``, ``1:30``) quoted."""
    if isinstance(value, dict):
        return CommentedMap((_to_node(k), _to_node(v)) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return CommentedSeq(_to_node(v) for v in value)
    if isinstance(value, str):
        try:
            plain = yaml.safe_load(value) == value
        except (yaml.YAMLError, ValueError):
            plain = False
        return value if plain else SingleQuotedScalarString(value)
    return value


def read_config_file(path: Path) -> Any:
    """Read a config file, choosing the format from the extension."""
    suffix = Path(path).suffix.lower()
    if suffix == ".properties":
        return read_properties(path)
    if suffix in (".yml", ".yaml"):
        return read_yaml(path)
    if suffix == ".json":
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    raise ValueError(f"Unsupported config file type: {path}")


def write_config_file(path: Path, data: Any) -> None:
    """Write a config file, choosing the format from the extension."""
    suffix = Path(path).suffix.lower()
    if suffix == ".properties":
        write_properties(path, data)
    elif suffix in (".yml", ".yaml"):
        write_yaml(path, data)
    elif suffix == ".json":
        atomic_write(path, json.dumps(data, indent=2))
    else:
        raise ValueError(f"Unsupported config file type: {path}")
