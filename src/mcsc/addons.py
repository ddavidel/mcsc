"""Mods and plugins ("addons") of a server.

An addon is a ``.jar`` file in the server's mods folder (Forge, Fabric) or
plugins folder (Paper). Only the ``.jar`` files directly inside the folder are
addons: subfolders (plugin data, configs) and other files (``.jar.disabled``,
...) are never listed nor touched.

These are plain file functions; :class:`mcsc.MinecraftServer` wraps them with
the server state checks (:meth:`~mcsc.MinecraftServer.list_addons`,
:meth:`~mcsc.MinecraftServer.add_addon`, :meth:`~mcsc.MinecraftServer.remove_addon`).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tomllib
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from mcsc.exceptions import AddonExistsError, AddonNotFoundError, InvalidAddonError

logger = logging.getLogger(__name__)

ADDON_SUFFIX = ".jar"
PARTIAL_SUFFIX = ".partial"


class AddonKind(StrEnum):
    """What a server loads from its addons folder."""

    MOD = "mod"
    PLUGIN = "plugin"


@dataclass(frozen=True)
class Addon:
    """A mod/plugin ``.jar`` installed on a server.

    ``name`` and ``version`` come from the jar's metadata (``fabric.mod.json``,
    ``META-INF/mods.toml``, ``plugin.yml``/``paper-plugin.yml``); ``None`` when
    missing or unreadable. ``modified`` is timezone-aware (UTC).
    """

    filename: str
    path: Path
    size: int
    modified: datetime
    name: str | None = None
    version: str | None = None


# ----------------------------------------------------------------- listing


def list_addons(folder: str | os.PathLike[str]) -> list[Addon]:
    """``.jar`` files directly inside ``folder``, sorted by file name (``[]`` if it doesn't exist)."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    addons = []
    for path in folder.iterdir():
        if not _is_addon_file(path):
            continue
        try:
            addons.append(_addon(path))
        except OSError:  # removed or locked meanwhile
            logger.debug("Can't read addon %s", path, exc_info=True)
    addons.sort(key=lambda a: a.filename.casefold())
    return addons


def _is_addon_file(path: Path) -> bool:
    return path.suffix.lower() == ADDON_SUFFIX and path.is_file()


def _addon(path: Path) -> Addon:
    stat = path.stat()
    name, version = read_metadata(path)
    return Addon(
        filename=path.name,
        path=path,
        size=stat.st_size,
        modified=datetime.fromtimestamp(stat.st_mtime, UTC),
        name=name,
        version=version,
    )


# -------------------------------------------------------------- add/remove


def copy_addon(
    source: str | os.PathLike[str],
    folder: str | os.PathLike[str],
    *,
    overwrite: bool = False,
) -> Addon:
    """Copy the ``.jar`` ``source`` into ``folder`` (created if missing), keeping its file name.

    The file is copied to ``<name>.partial`` and renamed when complete, so an
    interrupted copy never leaves a partial ``.jar``.

    Raises :class:`InvalidAddonError` (not a ``.jar``, not a zip archive,
    unsafe name), :class:`AddonExistsError` (a file with the same name exists
    and ``overwrite`` is ``False``), :class:`FileNotFoundError` (no ``source``)
    or :class:`OSError`.
    """
    source = Path(source)
    folder = Path(folder)
    name = _safe_name(source.name)
    if not source.is_file():
        raise FileNotFoundError(f"{source} doesn't exist")
    _check_jar(source)
    target = folder / name
    if target.exists():
        if not overwrite:
            raise AddonExistsError(f"{name!r} is already installed", filename=name)
        if _same_file(source, target):
            return _addon(target)
    folder.mkdir(parents=True, exist_ok=True)
    partial = folder / (name + PARTIAL_SUFFIX)
    try:
        shutil.copyfile(source, partial)
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    logger.info("Added addon %s to %s", name, folder)
    return _addon(target)


def delete_addon(folder: str | os.PathLike[str], filename: str) -> None:
    """Delete the ``.jar`` ``filename`` from ``folder``.

    Raises :class:`InvalidAddonError` (name with path separators, ``..`` or
    not a ``.jar``), :class:`AddonNotFoundError` or :class:`OSError` (e.g.
    file locked).
    """
    name = _safe_name(filename)
    path = Path(folder) / name
    if not path.is_file():
        raise AddonNotFoundError(f"{name!r} is not installed", filename=name)
    path.unlink()
    logger.info("Removed addon %s from %s", name, folder)


def _safe_name(filename: str) -> str:
    """``filename`` if it is a plain ``.jar`` file name (no folders), else :class:`InvalidAddonError`."""
    if (
        not isinstance(filename, str)
        or not filename.strip()
        or filename in (".", "..")
        or any(c in filename for c in ("/", "\\", ":", "\0"))
        or filename != filename.strip()
    ):
        raise InvalidAddonError(f"Invalid file name: {filename!r}", filename=str(filename))
    if not filename.lower().endswith(ADDON_SUFFIX) or len(filename) == len(ADDON_SUFFIX):
        raise InvalidAddonError(f"{filename!r} is not a .jar file", filename=filename)
    return filename


def _check_jar(path: Path) -> None:
    """:class:`InvalidAddonError` unless ``path`` is a readable zip archive."""
    try:
        valid = zipfile.is_zipfile(path)
        if valid:
            with zipfile.ZipFile(path) as jar:
                jar.namelist()
    except (OSError, zipfile.BadZipFile) as e:
        raise InvalidAddonError(
            f"{path.name!r} is not a valid .jar file", filename=path.name
        ) from e
    if not valid:
        raise InvalidAddonError(f"{path.name!r} is not a valid .jar file", filename=path.name)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


# ---------------------------------------------------------------- metadata


def read_metadata(path: str | os.PathLike[str]) -> tuple[str | None, str | None]:
    """``(name, version)`` of a mod/plugin jar, ``(None, None)`` if unknown.

    Reads, in order: ``fabric.mod.json`` (Fabric), ``META-INF/mods.toml`` /
    ``META-INF/neoforge.mods.toml`` (Forge), ``paper-plugin.yml`` /
    ``plugin.yml`` (Paper/Bukkit). Never raises.
    """
    try:
        with zipfile.ZipFile(path) as jar:
            names = set(jar.namelist())
            for entry, parse in _METADATA_READERS:
                if entry not in names:
                    continue
                try:
                    name, version = parse(jar.read(entry), jar, names)
                except Exception:  # noqa: BLE001 - bad metadata: try the next file
                    logger.debug("Bad %s in %s", entry, path, exc_info=True)
                    continue
                if name or version:
                    return name, version
    except Exception:  # noqa: BLE001 - unreadable jar: no metadata
        logger.debug("Can't read metadata of %s", path, exc_info=True)
    return None, None


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text or None


def _fabric(data: bytes, _jar: zipfile.ZipFile, _names: set[str]) -> tuple[str | None, str | None]:
    meta = json.loads(data.decode("utf-8-sig"))
    return _text(meta.get("name")) or _text(meta.get("id")), _text(meta.get("version"))


def _forge(data: bytes, jar: zipfile.ZipFile, names: set[str]) -> tuple[str | None, str | None]:
    meta = tomllib.loads(data.decode("utf-8-sig"))
    mods = meta.get("mods") or [{}]
    mod = mods[0] if isinstance(mods, list) and isinstance(mods[0], dict) else {}
    name = _text(mod.get("displayName")) or _text(mod.get("modId"))
    version = _text(mod.get("version"))
    if version and "${" in version:  # e.g. ${file.jarVersion}: the real one is in the manifest
        version = _manifest_version(jar, names)
    return name, version


def _manifest_version(jar: zipfile.ZipFile, names: set[str]) -> str | None:
    entry = "META-INF/MANIFEST.MF"
    if entry not in names:
        return None
    for line in jar.read(entry).decode("utf-8", errors="replace").splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() == "implementation-version":
            return _text(value)
    return None


def _bukkit(data: bytes, _jar: zipfile.ZipFile, _names: set[str]) -> tuple[str | None, str | None]:
    meta = yaml.safe_load(data.decode("utf-8-sig"))
    if not isinstance(meta, dict):
        return None, None
    return _text(meta.get("name")), _text(meta.get("version"))


_METADATA_READERS = (
    ("fabric.mod.json", _fabric),
    ("META-INF/mods.toml", _forge),
    ("META-INF/neoforge.mods.toml", _forge),
    ("paper-plugin.yml", _bukkit),
    ("plugin.yml", _bukkit),
)
