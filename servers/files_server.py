"""MCP-сервер для рабочей папки пользователя: чтение, поиск и правка файлов.

Все пути разрешаются только внутри FILES_ROOT (симлинки наружу тоже не пропускаются).
Инструменты чтения помечены readOnlyHint, изменяющие — нет, поэтому Policy Guard
пропускает их только в режимах write_mode=confirm (с подтверждением) или allow.
Удаления файлов нет намеренно.

Файлы с секретами (.env, ключи SSH, .polymcp/ с ключами PolyMCP, .git/ и т. п.) не читаются,
не ищутся, не показываются в списках и не перезаписываются: их содержимое ушло бы модели.

Ответы короткие: номера строк, обрезка длинных файлов и списков — чтобы модель
получала только нужный кусок, а не весь проект.

Запуск: FILES_ROOT=/path/to/project python servers/files_server.py
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
CREATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
MODIFY = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
             ".idea", ".vscode", "dist", "build", ".next", ".tox", "target"}
# Файлы и папки, содержимое которых нельзя отдавать модели: ключи, токены, пароли, git-конфиг.
SECRET_DIRS = {".git", ".polymcp", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".config"}
SECRET_FILES = [
    ".env", ".env.*", "*.env", ".envrc", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc", ".pgpass",
    ".git-credentials", "credentials", "credentials.*", "secrets.*", "*.secret", "*.secrets",
    "*.tfstate", "*.tfstate.*", ".htpasswd",
]
NOT_SECRET = {".env.example", ".env.sample", ".env.template"}
MAX_READ_LINES = 400
MAX_FILE_BYTES = 2_000_000
MAX_LIST = 300
MAX_MATCHES = 100

mcp = FastMCP("files", log_level="WARNING")


def _root() -> Path:
    value = os.environ.get("FILES_ROOT", "").strip()
    if not value:
        raise RuntimeError("FILES_ROOT is not set")
    root = Path(value).expanduser().resolve()
    if not root.is_dir():
        raise RuntimeError(f"FILES_ROOT {value!r} is not a directory")
    if root == Path(root.anchor):
        raise RuntimeError("FILES_ROOT must not be the filesystem root")
    return root


def is_secret(path: Path, root: Path | None = None) -> bool:
    """Путь ведёт к файлу или в папку с секретами (проверяются все части пути от корня)."""
    root = root or _root()
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    if any(part in SECRET_DIRS for part in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    if name in NOT_SECRET:
        return False
    return name in SECRET_DIRS or any(fnmatch.fnmatch(name.lower(), pattern) for pattern in SECRET_FILES)


def _inside(path: Path, root: Path) -> bool:
    resolved = path.resolve()
    return resolved == root or root in resolved.parents


def _hidden(path: Path, root: Path) -> bool:
    """Не показывать: секрет по имени, ссылка на секрет или ссылка за пределы рабочей папки."""
    return is_secret(path, root) or not _inside(path, root) or is_secret(path.resolve(), root)


def _resolve(path: str, must_exist: bool = True) -> Path:
    root = _root()
    raw = Path(path or ".").expanduser()
    joined = raw if raw.is_absolute() else root / raw
    candidate = joined.resolve()
    if candidate != root and root not in candidate.parents:
        raise PermissionError(f"Path {path!r} is outside the workspace")
    if is_secret(candidate, root) or (joined.is_absolute() and is_secret(Path(os.path.normpath(joined)), root)):
        raise PermissionError(f"{path!r} may contain secrets (keys, tokens, passwords); access is blocked")
    if must_exist and not candidate.exists():
        raise FileNotFoundError(f"{path!r} does not exist in the workspace")
    return candidate


def _rel(path: Path) -> str:
    return path.relative_to(_root()).as_posix() or "."


def _walk(base: Path):
    """Файлы под base без служебных каталогов, секретов и симлинков наружу, в стабильном порядке."""
    root = _root()
    for dirpath, dirnames, filenames in os.walk(base):
        # скрытые папки (.github, .streamlit…) видны; служебные и с секретами — нет (_hidden ниже)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not _hidden(Path(dirpath) / d, root))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if not _hidden(path, root):
                yield path


def _read_text(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"{_rel(path)} is larger than {MAX_FILE_BYTES // 1_000_000} MB")
    data = path.read_bytes()
    if b"\x00" in data[:8192]:
        raise ValueError(f"{_rel(path)} looks like a binary file")
    return data.decode("utf-8", errors="replace")


@mcp.tool(annotations=READ_ONLY)
def list_dir(path: str = ".", depth: int = 1) -> str:
    """List files and folders (sizes in bytes) under a workspace path, up to `depth` levels (max 4)."""
    base = _resolve(path)
    if not base.is_dir():
        raise NotADirectoryError(f"{path!r} is not a directory")
    depth = max(1, min(depth, 4))
    lines: list[str] = []

    root = _root()

    def visit(folder: Path, level: int) -> None:
        for entry in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if len(lines) >= MAX_LIST:
                return
            if _hidden(entry, root):
                continue  # секреты и симлинки наружу не показываем
            try:
                is_dir = entry.is_dir()
                size = None if is_dir else entry.stat().st_size
            except OSError:  # битый симлинк, нет прав — показываем, но не падаем
                lines.append(f"{'  ' * (level - 1)}{entry.name}  (unreadable)")
                continue
            if is_dir:
                if entry.name in SKIP_DIRS:
                    continue
                lines.append(f"{'  ' * (level - 1)}{entry.name}/")
                if level < depth:
                    visit(entry, level + 1)
            else:
                lines.append(f"{'  ' * (level - 1)}{entry.name}  {size}")

    visit(base, 1)
    if len(lines) >= MAX_LIST:
        lines.append(f"... (truncated at {MAX_LIST} entries; list a subfolder)")
    return "\n".join(lines) or "(empty directory)"


@mcp.tool(annotations=READ_ONLY)
def find_files(pattern: str, path: str = ".") -> str:
    """Find files by name glob (e.g. '*.py', 'test_*.js', '*config*') under a workspace path."""
    base = _resolve(path)
    found = [_rel(p) for p in _walk(base) if fnmatch.fnmatch(p.name, pattern) or fnmatch.fnmatch(_rel(p), pattern)]
    if not found:
        return f"No files matching {pattern!r}"
    more = f"\n... and {len(found) - MAX_LIST} more" if len(found) > MAX_LIST else ""
    return "\n".join(found[:MAX_LIST]) + more


@mcp.tool(annotations=READ_ONLY)
def search_text(query: str, path: str = ".", glob: str = "*", regex: bool = False,
                case_sensitive: bool = False) -> str:
    """Search file contents for text (or a regex) under a workspace path. Returns path:line: text."""
    base = _resolve(path)
    flags = 0 if case_sensitive else re.IGNORECASE
    matcher = re.compile(query if regex else re.escape(query), flags)
    files = [base] if base.is_file() else [p for p in _walk(base) if fnmatch.fnmatch(p.name, glob)]
    hits: list[str] = []
    for file in files:
        try:
            text = _read_text(file)
        except (ValueError, OSError):
            continue
        for no, line in enumerate(text.splitlines(), 1):
            if matcher.search(line):
                hits.append(f"{_rel(file)}:{no}: {line.strip()[:200]}")
                if len(hits) >= MAX_MATCHES:
                    return "\n".join(hits) + f"\n... (stopped at {MAX_MATCHES} matches; narrow the search)"
    return "\n".join(hits) or f"No matches for {query!r}"


@mcp.tool(annotations=READ_ONLY)
def read_file(path: str, start_line: int = 1, max_lines: int = 200) -> str:
    """Read a text file with line numbers, from start_line, at most max_lines (max 400) lines."""
    file = _resolve(path)
    if file.is_dir():
        raise IsADirectoryError(f"{path!r} is a directory; use list_dir")
    lines = _read_text(file).splitlines()
    start = max(1, start_line)
    count = max(1, min(max_lines, MAX_READ_LINES))
    chunk = lines[start - 1:start - 1 + count]
    body = "\n".join(f"{start + i:>5}  {line}" for i, line in enumerate(chunk))
    end = start + len(chunk) - 1
    note = f"\n... (lines {start}-{end} of {len(lines)}; read further with start_line={end + 1})" \
        if end < len(lines) else ""
    return f"{_rel(file)} ({len(lines)} lines)\n{body}{note}"


@mcp.tool(annotations=CREATE)
def write_file(path: str, content: str, overwrite: bool = False) -> str:
    """Create a new text file (parent folders are created). Set overwrite=true to replace an existing file."""
    file = _resolve(path, must_exist=False)
    if file.exists() and not overwrite:
        raise FileExistsError(f"{path!r} already exists; use edit_file or overwrite=true")
    if file.is_dir():
        raise IsADirectoryError(f"{path!r} is a directory")
    existed = file.exists()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content.encode("utf-8"))  # байты как есть: без подмены \n на \r\n в Windows
    return f"{'Overwrote' if existed else 'Created'} {_rel(file)} ({len(content.splitlines())} lines)"


@mcp.tool(annotations=MODIFY)
def edit_file(path: str, old_text: str, new_text: str) -> str:
    """Replace an exact fragment of a text file. old_text must occur exactly once (include surrounding lines)."""
    file = _resolve(path)
    _read_text(file)  # проверки размера и бинарности
    try:
        text = file.read_bytes().decode("utf-8")  # строго: иначе запись испортила бы другую кодировку
    except UnicodeDecodeError as exc:
        raise ValueError(f"{_rel(file)} is not UTF-8 text; editing it would corrupt it") from exc
    count = text.count(old_text) if old_text else 0
    if count == 0 and old_text and "\r\n" in text and "\r\n" not in old_text:  # переводы строк Windows
        old_text, new_text = old_text.replace("\n", "\r\n"), new_text.replace("\n", "\r\n")
        count = text.count(old_text)
    if count != 1:
        raise ValueError(f"old_text occurs {count} times in {_rel(file)}; it must occur exactly once")
    start_line = text[: text.index(old_text)].count("\n") + 1
    file.write_bytes(text.replace(old_text, new_text, 1).encode("utf-8"))
    return (f"Edited {_rel(file)} at line {start_line}: "
            f"-{len(old_text.splitlines())} +{len(new_text.splitlines())} lines")


@mcp.tool(annotations=CREATE)
def make_dir(path: str) -> str:
    """Create a folder (and missing parents) in the workspace."""
    folder = _resolve(path, must_exist=False)
    folder.mkdir(parents=True, exist_ok=True)
    return f"Folder {_rel(folder)} is ready"


if __name__ == "__main__":
    mcp.run()
