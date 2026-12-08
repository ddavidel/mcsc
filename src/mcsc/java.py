"""Java runtimes: which Java a Minecraft version needs, probing and automatic downloads.

- :func:`required_java` / :class:`JavaRequirements`: Java major version required by a
  Minecraft version (Mojang version manifest, cached on disk, with a fallback table).
- :func:`probe_java`: version of an existing ``java`` executable.
- :class:`JavaManager`: Eclipse Temurin runtimes downloaded from Adoptium into a
  folder shared by every server. Runtimes are never removed automatically.
- :func:`diagnose_java_error`: Java version a crashed server needed
  (``UnsupportedClassVersionError``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import requests

from mcsc.backup import check_free_space
from mcsc.config import ServerType
from mcsc.download import DownloadProgress, ProgressLog, download_file
from mcsc.events import JavaInstallFinished
from mcsc.exceptions import (
    DownloadError,
    InstallCancelledError,
    InstallError,
    UnsupportedPlatformError,
)
from mcsc.system import NO_WINDOW_FLAGS
from mcsc.versions import minecraft_version, version_key

logger = logging.getLogger(__name__)

MOJANG_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
ADOPTIUM_API_URL = "https://api.adoptium.net"

JAVA_EXECUTABLE = "java.exe" if sys.platform == "win32" else "java"

LogCallback = Callable[[str], object]
FetchJson = Callable[[str, "dict[str, Any] | None"], Any]
"""``(url, query params) -> decoded JSON``; raises :class:`DownloadError` on failure."""


# ------------------------------------------------------------------ models


@dataclass(frozen=True)
class JavaRuntime:
    """A Java installation."""

    major: int
    """Feature release (``8``, ``17``, ``21``...)."""
    version: str
    """Full version (``"21.0.5+11"``, ``"1.8.0_432"``...)."""
    path: Path
    """The ``java`` executable."""
    home: Path
    managed: bool
    """Downloaded and managed by :class:`JavaManager`."""
    vendor: str | None = None


@dataclass(frozen=True)
class JavaRequirement:
    """Java needed by a Minecraft version."""

    minecraft_version: str
    major: int
    source: Literal["manifest", "cache", "fallback"]


def java_satisfies(found: int, required: int) -> bool:
    """A Java ``found`` can run a server that requires ``required``.

    Newer Java runs Minecraft 1.17+ fine; Java 8 servers (Minecraft < 1.17)
    get Java 8 exactly when mcsc chooses the runtime (see :meth:`JavaManager.find`).
    """
    return found >= required


# ------------------------------------------------------------ requirements


def fallback_java_major(version: str) -> int:
    """Java major version for ``version`` without network access.

    ``< 1.17 -> 8``, ``1.17.x -> 16``, ``1.18 - 1.20.4 -> 17``,
    ``1.20.5 - 1.21.x -> 21``, ``>= 26.1 -> 25``. Snapshots (``24w14a``) are
    mapped by their year and week.
    """
    mc = minecraft_version(version)
    snapshot = re.fullmatch(r"(\d{2})w(\d{2})[a-z]+", mc)
    if snapshot:
        year_week = (int(snapshot[1]), int(snapshot[2]))
        if year_week >= (26, 1):
            return 25
        if year_week >= (24, 14):
            return 21
        if year_week >= (21, 37):
            return 17
        if year_week >= (21, 19):
            return 16
        return 8
    key = version_key(mc)
    if key >= (26, 1):
        return 25
    if key >= (1, 20, 5):
        return 21
    if key >= (1, 18):
        return 17
    if key >= (1, 17):
        return 16
    return 8


def _http_get_json(url: str, params: dict[str, Any] | None = None, *, timeout: float = 10) -> Any:
    try:
        response = requests.get(url, params=params, timeout=timeout)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        raise DownloadError(f"Can't load {url}: {e}") from e


class JavaRequirements:
    """Java major version required by each Minecraft version.

    Read from ``javaVersion.majorVersion`` of the Mojang version manifest
    (fetched lazily, thread-safe), cached in ``cache_file`` so later lookups
    need no network; falls back to :func:`fallback_java_major` when offline or
    for versions unknown to Mojang. After a network failure the manifest is
    not retried for ``retry_after`` seconds.
    """

    def __init__(
        self,
        cache_file: str | os.PathLike[str] | None = None,
        *,
        manifest_url: str = MOJANG_MANIFEST_URL,
        fetch_json: FetchJson | None = None,
        timeout: float = 10,
        retry_after: float = 300,
    ) -> None:
        self.cache_file = Path(cache_file) if cache_file else None
        self.manifest_url = manifest_url
        self.timeout = timeout
        self.retry_after = retry_after
        self._fetch = fetch_json or (lambda url, params: _http_get_json(url, params, timeout=timeout))
        self._cache: dict[str, int] | None = None
        self._manifest: dict[str, str] | None = None
        self._failed_at: float | None = None
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()

    def _load_cache(self) -> dict[str, int]:
        if self._cache is None:
            self._cache = {}
            if self.cache_file is not None and self.cache_file.is_file():
                try:
                    data = json.loads(self.cache_file.read_text(encoding="utf-8"))
                    self._cache = {str(k): int(v) for k, v in data.items()}
                except (OSError, ValueError, TypeError, AttributeError):
                    logger.warning("Ignoring unreadable Java requirements cache %s", self.cache_file)
        return self._cache

    def _store(self, mc: str, major: int) -> None:
        with self._lock:
            cache = self._load_cache()
            cache[mc] = major
            if self.cache_file is None:
                return
            try:
                self.cache_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.cache_file.with_name(self.cache_file.name + ".tmp")
                tmp.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
                os.replace(tmp, self.cache_file)
            except OSError:
                logger.exception("Can't write the Java requirements cache %s", self.cache_file)

    def cached(self, version: str) -> int | None:
        """Cached requirement of ``version`` (no network), ``None`` if unknown."""
        with self._lock:
            return self._load_cache().get(minecraft_version(version))

    def _from_manifest(self, mc: str) -> int | None:
        with self._fetch_lock:
            if self._failed_at is not None and time.monotonic() - self._failed_at < self.retry_after:
                return None
            try:
                if self._manifest is None:
                    data = self._fetch(self.manifest_url, None)
                    self._manifest = {
                        str(v["id"]): str(v["url"]) for v in data.get("versions", []) if "url" in v
                    }
                url = self._manifest.get(mc)
                if url is None:
                    return None
                details = self._fetch(url, None)
            except (DownloadError, KeyError, TypeError, AttributeError) as e:
                logger.warning("Can't read the Java requirement of %s from Mojang: %s", mc, e)
                self._failed_at = time.monotonic()
                return None
        java = details.get("javaVersion") if isinstance(details, dict) else None
        try:
            return int(java["majorVersion"]) if java else 8  # very old versions: no javaVersion
        except (KeyError, TypeError, ValueError):
            return None

    def required(self, version: str, server_type: ServerType | None = None) -> JavaRequirement:
        """Java needed by ``version`` (a server version id, e.g. ``"1.20.6-50.1.39"``).

        ``server_type`` is accepted for future per-type rules; the Minecraft
        part of the version decides today.
        """
        mc = minecraft_version(version)
        cached = self.cached(mc)
        if cached is not None:
            return JavaRequirement(mc, cached, "cache")
        major = self._from_manifest(mc)
        if major is not None:
            self._store(mc, major)
            return JavaRequirement(mc, major, "manifest")
        return JavaRequirement(mc, fallback_java_major(mc), "fallback")


_default_requirements = JavaRequirements()


def required_java(version: str, server_type: ServerType | None = None) -> JavaRequirement:
    """Java needed by ``version``, using a process-wide :class:`JavaRequirements` (no disk cache).

    Prefer :meth:`JavaManager.requirement`, which caches on disk.
    """
    return _default_requirements.required(version, server_type)


# ------------------------------------------------------------------- probe

_PROPERTY_RE = re.compile(r"^\s*([\w.]+) = (.*)$", re.M)
_VERSION_RE = re.compile(r'version "(\d+)(?:\.(\d+))?[^"]*"')
_probe_cache: dict[tuple[str, int], JavaRuntime | None] = {}
_probe_lock = threading.Lock()


def _resolve_executable(path: str | os.PathLike[str]) -> Path | None:
    text = str(path)
    candidate = Path(text)
    if candidate.is_file():
        return candidate.resolve()
    found = shutil.which(text)
    return Path(found).resolve() if found else None


def _parse_major(spec: str | None, output: str) -> int | None:
    if spec:
        parts = spec.split(".")
        try:
            return int(parts[1]) if parts[0] == "1" and len(parts) > 1 else int(parts[0])
        except ValueError:
            pass
    match = _VERSION_RE.search(output)
    if match:
        first = int(match[1])
        return int(match[2]) if first == 1 and match[2] else first
    return None


def probe_java(path: str | os.PathLike[str], *, timeout: float = 15) -> JavaRuntime | None:
    """Run ``path -XshowSettings:properties -version`` and read its version.

    ``path`` may be a command on ``PATH`` (``"java"``). Returns ``None`` if it
    doesn't exist or isn't a working Java. Results are cached per executable
    and modification time, so repeated starts don't spawn Java again.
    """
    exe = _resolve_executable(path)
    if exe is None:
        return None
    try:
        key = (str(exe), os.stat(exe).st_mtime_ns)
    except OSError:
        return None
    with _probe_lock:
        if key in _probe_cache:
            return _probe_cache[key]
    try:
        result = subprocess.run(
            [str(exe), "-XshowSettings:properties", "-version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=NO_WINDOW_FLAGS,
        )
        output = (result.stderr or "") + (result.stdout or "")
    except (OSError, subprocess.SubprocessError) as e:
        logger.info("Can't run %s: %s", exe, e)
        output = ""
    props = dict(_PROPERTY_RE.findall(output))
    major = _parse_major(props.get("java.specification.version"), output)
    runtime = None
    if major is not None:
        version = props.get("java.runtime.version") or props.get("java.version") or str(major)
        home = Path(props["java.home"]) if props.get("java.home") else exe.parent.parent
        runtime = JavaRuntime(
            major=major,
            version=version,
            path=exe,
            home=home,
            managed=False,
            vendor=props.get("java.vendor"),
        )
    with _probe_lock:
        _probe_cache[key] = runtime
    return runtime


# -------------------------------------------------------------- diagnosis

_CLASS_VERSION_RE = re.compile(r"class file version (\d+)(?:\.\d+)?")


def diagnose_java_error(lines: Iterable[str]) -> int | None:
    """Java major version required according to an ``UnsupportedClassVersionError`` in ``lines``.

    ``"... (class file version 65.0), this version of the Java Runtime only
    recognizes class file versions up to 61.0"`` -> ``21``. ``None`` if the
    output shows no such error.
    """
    text = "\n".join(lines)
    if "UnsupportedClassVersionError" not in text and "class file version" not in text:
        return None
    match = _CLASS_VERSION_RE.search(text)
    if match is None:
        return None
    class_version = int(match[1])
    return class_version - 44 if class_version >= 45 else None


# --------------------------------------------------------------- platform


def adoptium_platform() -> tuple[str, str]:
    """``(os, architecture)`` as named by the Adoptium API.

    Raises :class:`UnsupportedPlatformError` for systems without Temurin builds.
    """
    if sys.platform == "win32":
        os_name = "windows"
    elif sys.platform == "darwin":
        os_name = "mac"
    elif sys.platform.startswith("linux"):
        os_name = "alpine-linux" if Path("/etc/alpine-release").exists() else "linux"
    elif sys.platform.startswith("aix"):
        os_name = "aix"
    else:
        os_name = sys.platform
        raise UnsupportedPlatformError(
            f"No automatic Java for {sys.platform}: set a custom Java path", os=os_name
        )
    machine = platform.machine().lower()
    arch = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
        "i386": "x32",
        "i686": "x32",
        "x86": "x32",
        "armv7l": "arm",
        "armv7": "arm",
        "ppc64le": "ppc64le",
        "s390x": "s390x",
        "riscv64": "riscv64",
    }.get(machine)
    if arch is None:
        raise UnsupportedPlatformError(
            f"No automatic Java for {os_name}/{machine or 'unknown'}: set a custom Java path",
            os=os_name,
            arch=machine,
        )
    return os_name, arch


# ------------------------------------------------------------- extraction


def _check_member(target: Path, name: str) -> Path:
    pure = PurePosixPath(name.replace("\\", "/"))
    if pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", name):
        raise InstallError(f"Unsafe path in the Java archive: {name!r}")
    dest = (target / Path(*pure.parts)).resolve() if pure.parts else target
    if not dest.is_relative_to(target):
        raise InstallError(f"Unsafe path in the Java archive: {name!r}")
    return dest


def extract_runtime_archive(
    archive: Path, target: Path, *, cancel: threading.Event | None = None
) -> None:
    """Extract a ``.zip`` or ``.tar.gz`` JRE into ``target``, refusing entries outside it."""
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()

    def check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise InstallCancelledError("Java installation cancelled")

    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                check_cancel()
                dest = _check_member(root, info.filename)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise InstallError(f"Unexpected link in the Java archive: {info.filename!r}")
                if info.is_dir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                if mode & 0o111 and os.name != "nt":
                    dest.chmod(dest.stat().st_mode | 0o755)
        return

    try:
        with tarfile.open(archive, "r:*") as tf:
            for member in tf:
                check_cancel()
                _check_member(root, member.name)
                tf.extract(member, root, filter="data")
    except (tarfile.TarError, tarfile.FilterError) as e:
        raise InstallError(f"Invalid Java archive {archive.name}: {e}") from e


def _find_home(root: Path) -> Path | None:
    """Java home under ``root``: the folder whose ``bin`` has the ``java`` executable (shallowest)."""
    best: Path | None = None
    for exe in root.rglob(JAVA_EXECUTABLE):
        if exe.parent.name != "bin" or not exe.is_file():
            continue
        home = exe.parent.parent
        if best is None or len(home.parts) < len(best.parts):
            best = home
    return best


# ---------------------------------------------------------------- manager

JavaInstallListener = Callable[[JavaInstallFinished], Any]


class JavaManager:
    """Eclipse Temurin JREs downloaded from Adoptium into ``java_dir``.

    Each runtime lives in ``java_dir/temurin-<feature>/`` with a
    ``mcsc-runtime.json`` describing it; runtimes are shared by every server
    and never removed automatically. Installs are atomic (extracted into
    ``*.part`` and renamed when complete), verified with SHA-256 and
    serialized per Java version: a second caller waits for the first download.
    The Java requirement cache is ``java_dir/requirements.json``.

    Every method may block (network, disk): call them from a worker thread in
    async code.
    """

    PREFIX = "temurin-"
    METADATA = "mcsc-runtime.json"
    EXTRA_FREE_SPACE = 50 * 1024 * 1024

    def __init__(
        self,
        java_dir: str | os.PathLike[str],
        *,
        api_url: str = ADOPTIUM_API_URL,
        requirements: JavaRequirements | None = None,
        fetch_json: FetchJson | None = None,
        timeout: float = 30,
    ) -> None:
        self.java_dir = Path(java_dir)
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.requirements = requirements or JavaRequirements(self.java_dir / "requirements.json")
        self._fetch = fetch_json or (lambda url, params: _http_get_json(url, params, timeout=timeout))
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._installing = 0
        self._listeners: list[JavaInstallListener] = []

    def __repr__(self) -> str:
        return f"<JavaManager {self.java_dir}>"

    # ---------------------------------------------------------- listeners

    def add_install_listener(self, listener: JavaInstallListener) -> None:
        """Called with a :class:`~mcsc.events.JavaInstallFinished` after every download (from the installing thread)."""
        self._listeners.append(listener)

    def remove_install_listener(self, listener: JavaInstallListener) -> None:
        self._listeners.remove(listener)

    def _emit(self, event: JavaInstallFinished) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:  # noqa: BLE001 - a listener must not break the install
                logger.exception("Java install listener %r failed", listener)

    # -------------------------------------------------------------- query

    def requirement(self, version: str, server_type: ServerType | None = None) -> JavaRequirement:
        """Java needed by a server version (see :class:`JavaRequirements`)."""
        return self.requirements.required(version, server_type)

    @staticmethod
    def platform() -> tuple[str, str]:
        """``(os, arch)`` for Adoptium; raises :class:`UnsupportedPlatformError`."""
        return adoptium_platform()

    def _runtime_dir(self, feature: int) -> Path:
        return self.java_dir / f"{self.PREFIX}{feature}"

    def _runtime_at(self, folder: Path) -> JavaRuntime | None:
        try:
            data = json.loads((folder / self.METADATA).read_text(encoding="utf-8"))
            home = folder / data["home"]
            exe = home / "bin" / JAVA_EXECUTABLE
            if not exe.is_file():
                return None
            return JavaRuntime(
                major=int(data["major"]),
                version=str(data.get("version") or data["major"]),
                path=exe,
                home=home,
                managed=True,
                vendor=data.get("vendor"),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def installed(self) -> list[JavaRuntime]:
        """Runtimes installed in :attr:`java_dir`, oldest Java first."""
        if not self.java_dir.is_dir():
            return []
        runtimes = []
        for folder in self.java_dir.glob(f"{self.PREFIX}*"):
            if folder.name.endswith(".part") or not folder.is_dir():
                continue
            runtime = self._runtime_at(folder)
            if runtime is not None:
                runtimes.append(runtime)
        return sorted(runtimes, key=lambda r: r.major)

    def find(self, major: int) -> JavaRuntime | None:
        """Installed runtime for a server needing Java ``major``, without network.

        Java 8 must be exactly 8; for later versions the oldest installed
        runtime ``>= major`` is used.
        """
        for runtime in self.installed():
            if (runtime.major == major) if major <= 8 else runtime.major >= major:
                return runtime
        return None

    # ------------------------------------------------------------ install

    def _lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    @staticmethod
    def _acquire(
        lock: threading.Lock,
        cancel: threading.Event | None,
        log: LogCallback | None,
        waiting_message: str,
    ) -> None:
        if lock.acquire(blocking=False):
            return
        if log is not None:
            log(waiting_message)
        while not lock.acquire(timeout=0.2):
            if cancel is not None and cancel.is_set():
                raise InstallCancelledError("Java installation cancelled")

    def ensure(
        self,
        major: int,
        *,
        progress: DownloadProgress | None = None,
        cancel: threading.Event | None = None,
        log: LogCallback | None = None,
    ) -> JavaRuntime:
        """:meth:`find` the runtime for Java ``major``, downloading it if missing."""
        runtime = self.find(major)
        if runtime is not None:
            return runtime
        lock = self._lock(f"major-{major}")
        self._acquire(lock, cancel, log, f"Waiting for the download of Java {major}…")
        try:
            runtime = self.find(major)
            if runtime is not None:
                return runtime
            return self.install(major, progress=progress, cancel=cancel, log=log)
        finally:
            lock.release()

    def _select_asset(self, major: int, os_name: str, arch: str) -> tuple[dict[str, Any], int]:
        releases = self._fetch(f"{self.api_url}/v3/info/available_releases", None)
        available = sorted(int(r) for r in (releases or {}).get("available_releases", []))
        candidates = [major] if major <= 8 else [r for r in available if r >= major]
        params = {"architecture": arch, "image_type": "jre", "os": os_name, "vendor": "eclipse"}
        for feature in candidates:
            try:
                assets = self._fetch(
                    f"{self.api_url}/v3/assets/latest/{feature}/hotspot", params
                )
            except DownloadError:
                if feature == candidates[-1]:
                    raise
                continue
            for asset in assets or []:
                package = (asset.get("binary") or {}).get("package") or {}
                if package.get("link") and package.get("checksum") and package.get("name"):
                    return asset, feature
        raise UnsupportedPlatformError(
            f"No Temurin Java {major}+ build for {os_name}/{arch}: set a custom Java path",
            os=os_name,
            arch=arch,
        )

    def install(
        self,
        major: int,
        *,
        progress: DownloadProgress | None = None,
        cancel: threading.Event | None = None,
        log: LogCallback | None = None,
    ) -> JavaRuntime:
        """Download the oldest Temurin JRE ``>= major`` (exactly 8 for Java 8). Blocking.

        Prefer :meth:`ensure`, which reuses installed runtimes. Raises
        :class:`UnsupportedPlatformError`, :class:`DownloadError`,
        :class:`InstallError`, :class:`InsufficientDiskSpaceError` or
        :class:`InstallCancelledError`.
        """
        started = time.monotonic()
        os_name, arch = "unknown", "unknown"
        feature: int | None = None
        with self._locks_guard:
            self._installing += 1
        try:
            os_name, arch = self.platform()
            asset, feature = self._select_asset(major, os_name, arch)
            lock = self._lock(f"feature-{feature}")
            self._acquire(lock, cancel, log, f"Waiting for the download of Java {feature}…")
            try:
                runtime = self._runtime_at(self._runtime_dir(feature))
                if runtime is None:
                    runtime = self._install_asset(asset, feature, progress, cancel, log)
            finally:
                lock.release()
        except BaseException as e:
            self._emit(
                JavaInstallFinished(
                    major, feature, os_name, arch, False, time.monotonic() - started, e
                )
            )
            raise
        finally:
            with self._locks_guard:
                self._installing -= 1
        self._emit(
            JavaInstallFinished(major, feature, os_name, arch, True, time.monotonic() - started)
        )
        return runtime

    def _install_asset(
        self,
        asset: dict[str, Any],
        feature: int,
        progress: DownloadProgress | None,
        cancel: threading.Event | None,
        log: LogCallback | None,
    ) -> JavaRuntime:
        package = asset["binary"]["package"]
        name = Path(str(package["name"])).name
        size = int(package.get("size") or 0)
        version = (asset.get("version") or {}).get("openjdk_version") or asset.get(
            "release_name", str(feature)
        )
        version = str(version).removeprefix("jdk-").removeprefix("jdk")
        label = f"Downloading Java {feature} (Temurin {version})"

        self.java_dir.mkdir(parents=True, exist_ok=True)
        check_free_space(self.java_dir, size * 4 + self.EXTRA_FREE_SPACE, f"installing Java {feature}")
        archive = self.java_dir / name
        staging = self.java_dir / f"{self.PREFIX}{feature}.part"
        target = self._runtime_dir(feature)
        logger.info("Installing Temurin %s from %s", version, package["link"])

        report = ProgressLog(label, log) if log is not None else None

        def on_progress(done: int, total: int | None) -> None:
            if report is not None:
                report(done, total)
            if progress is not None:
                progress(done, total)

        try:
            download_file(
                package["link"], archive, timeout=self.timeout, progress=on_progress, cancel=cancel
            )
            digest = hashlib.sha256()
            with open(archive, "rb") as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest().lower() != str(package["checksum"]).lower():
                raise DownloadError(f"Checksum mismatch for {name}: the download is corrupted")
            if log is not None:
                log(f"Extracting Java {feature}…")
            if staging.exists():
                shutil.rmtree(staging)
            extract_runtime_archive(archive, staging, cancel=cancel)
            home = _find_home(staging)
            if home is None:
                raise InstallError(f"No {JAVA_EXECUTABLE} in {name}")
            exe = home / "bin" / JAVA_EXECUTABLE
            if os.name != "nt":
                exe.chmod(exe.stat().st_mode | 0o755)
            (staging / self.METADATA).write_text(
                json.dumps(
                    {
                        "major": feature,
                        "version": version,
                        "vendor": "Eclipse Adoptium",
                        "release_name": asset.get("release_name"),
                        "home": home.relative_to(staging).as_posix(),
                        "image_type": "jre",
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            if cancel is not None and cancel.is_set():
                raise InstallCancelledError("Java installation cancelled")
            if target.exists():
                shutil.rmtree(target)  # broken leftover without metadata
            os.replace(staging, target)
        finally:
            archive.unlink(missing_ok=True)
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        runtime = self._runtime_at(target)
        if runtime is None:
            raise InstallError(f"Java {feature} was installed but can't be found in {target}")
        if log is not None:
            log(f"Java {feature} (Temurin {version}) installed")
        logger.info("Installed Temurin %s into %s", version, target)
        return runtime

    def cleanup_partial(self) -> list[Path]:
        """Remove leftovers of interrupted downloads (``*.part``, archives). Returns the removed paths.

        Does nothing while an install is running. Installed runtimes are never touched.
        """
        with self._locks_guard:
            if self._installing or not self.java_dir.is_dir():
                return []
        removed = []
        for path in self.java_dir.iterdir():
            leftover = path.name.endswith(".part") or (
                path.is_file() and path.name.endswith((".zip", ".tar.gz", ".tmp"))
            )
            if not leftover:
                continue
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                removed.append(path)
            except OSError:
                logger.exception("Can't remove Java leftover %s", path)
        return removed
