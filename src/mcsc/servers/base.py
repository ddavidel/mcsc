"""Base server model shared by every server type."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from mcsc import addons as _addons
from mcsc.addons import Addon, AddonKind
from mcsc.config import JAVA_AUTO, ServerConfig, ServerState, ServerType
from mcsc.download import ProgressLog, download_file
from mcsc.events import (
    JavaExitDiagnosis,
    JavaSwitchedToAuto,
    JavaSwitchReason,
    ServerEvent,
    ServerInstalled,
)
from mcsc.exceptions import (
    AddonsNotSupportedError,
    DownloadError,
    EulaNotAcceptedError,
    IncompatibleJavaError,
    InstallCancelledError,
    JavaNotFoundError,
    JavaNotInstalledError,
    ServerBusyError,
    ServerNotInstalledError,
    ServerNotRunningError,
    ServerRunningError,
    UnsupportedPlatformError,
)
from mcsc.files import append_properties, read_config_file, read_properties, write_config_file
from mcsc.java import JavaRuntime, diagnose_java_error, java_satisfies, probe_java
from mcsc.monitor import ProcessMonitor
from mcsc.system import NO_WINDOW_FLAGS

if TYPE_CHECKING:
    from mcsc.java import JavaManager
    from mcsc.versions import VersionCatalog

logger = logging.getLogger(__name__)

OutputListener = Callable[["MinecraftServer", str], Any]
"""``(server, line)``; may be sync or async."""

StateListener = Callable[["MinecraftServer", ServerState, ServerState], Any]
"""``(server, old_state, new_state)``; may be sync or async."""

EventListener = Callable[["MinecraftServer", ServerEvent], Any]
"""``(server, event)``; may be sync or async. See :mod:`mcsc.events`."""

LOG_PREFIX = "[MCSC]"
"""Prefix of the console lines written by mcsc itself (installation progress, Java changes)."""

# Printed by Vanilla, Paper, Forge and Fabric once the world is loaded.
READY_PATTERN = re.compile(r"Done \([\d.,]+s\)!")

_STREAM_LIMIT = 1024 * 1024  # max console line length


class MinecraftServer:
    """A Minecraft server living in its own folder.

    Lifecycle: :meth:`start` / :meth:`stop` as needed. :meth:`start` returns
    as soon as the process is spawned; use :meth:`wait` to wait for it to
    exit. The state goes ``STOPPED -> STARTING -> RUNNING -> STOPPING ->
    STOPPED``; ``RUNNING`` is reached when the server prints its "Done" line.

    A server that is not installed yet (``config.installed`` is ``False``)
    downloads its files on start, in the ``INSTALLING`` state
    (``STOPPED -> INSTALLING -> STARTING``). With a ``java`` manager, the Java
    runtime is resolved on every start (and downloaded if needed, also in
    ``INSTALLING``: an installed server goes ``STARTING -> INSTALLING ->
    STARTING`` then). Progress is written to the console as lines starting
    with :data:`LOG_PREFIX`.

    Console output is kept in :attr:`output` (last ``output_buffer`` lines)
    and pushed to output listeners.

    ``java``, ``catalog`` and ``on_config_changed`` (called, possibly from a
    worker thread, when mcsc changes the config: ``installed``, ``java_path``)
    are provided by :class:`mcsc.ServerManager`. Without ``java`` the
    configured ``java_path`` is used as is (``"auto"`` means ``"java"``).
    """

    server_type: ClassVar[ServerType]
    JAR_NAME: ClassVar[str] = "server.jar"
    CONFIG_FILES: ClassVar[tuple[str, ...]] = ("server.properties",)
    STOP_COMMAND: ClassVar[str] = "stop"
    addon_kind: ClassVar[AddonKind | None] = None
    """What the server loads from :attr:`addons_dir` (mods, plugins), ``None`` if nothing."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        output_buffer: int = 300,
        java: JavaManager | None = None,
        catalog: VersionCatalog | None = None,
        on_config_changed: Callable[[], Any] | None = None,
    ) -> None:
        if config.path is None:
            raise ValueError("ServerConfig.path must be set")
        self.config = config
        self.java = java
        self.catalog = catalog
        self._on_config_changed = on_config_changed
        self.output: deque[str] = deque(maxlen=output_buffer)
        self.monitor = ProcessMonitor()
        self._state = ServerState.STOPPED
        self._process: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task] = []
        self._exited: asyncio.Event | None = None
        self._returncode: int | None = None
        self._operation: str | None = None
        self._output_listeners: list[OutputListener] = []
        self._state_listeners: list[StateListener] = []
        self._event_listeners: list[EventListener] = []
        # The event loop only keeps weak references to tasks
        self._listener_tasks: set[asyncio.Future] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancel: threading.Event | None = None
        self._installer_process: subprocess.Popen[str] | None = None
        self._java_runtime: JavaRuntime | None = None
        self._java_override: str | None = None
        self._java_retried = False
        self._exit_diagnosis: JavaExitDiagnosis | None = None

    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} {self.name!r} id={self.id} "
            f"version={self.version} state={self.state}>"
        )

    def __str__(self) -> str:
        return self.name

    # ------------------------------------------------------------------ info

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def version(self) -> str:
        return self.config.version

    @property
    def path(self) -> Path:
        """Root folder of the server."""
        assert self.config.path is not None
        return self.config.path

    @property
    def server_dir(self) -> Path:
        """Folder the server runs in (where ``server.properties`` lives)."""
        return self.path

    @property
    def jar_path(self) -> Path:
        return self.server_dir / self.JAR_NAME

    @property
    def port(self) -> int:
        """Port the server listens on: ``server-port`` of ``server.properties``.

        ``config.port`` if the file or the key is missing, or the value isn't a valid port.
        """
        value = self._network_properties().get("server-port", "")
        try:
            port = int(value)
        except ValueError:
            return self.config.port
        return port if 1 <= port <= 65535 else self.config.port

    @property
    def address(self) -> str | None:
        """Address the server binds to (``None``: all interfaces): ``server-ip`` of ``server.properties``.

        ``config.address`` if the file or the key is missing.
        """
        value = self._network_properties().get("server-ip")
        if value is None:
            return self.config.address
        # Java escapes colons when it saves the file (IPv6: "\\:\\:1")
        return value.replace("\\", "") or None

    @property
    def socket_address(self) -> str:
        return f"{self.address or '0.0.0.0'}:{self.port}"

    def _network_properties(self) -> dict[str, str]:
        """``server.properties`` for :attr:`port` and :attr:`address`, ``{}`` if it can't be read."""
        try:
            # A badly encoded motd must not hide the port
            return read_properties(self.config_file_path("server.properties"), errors="replace")
        except OSError:
            return {}

    def _write_missing_network_properties(self) -> None:
        """Add ``server-port`` / ``server-ip`` from the config to ``server.properties`` if missing.

        Only matters before the first start: then the server writes every key itself.
        """
        path = self.config_file_path("server.properties")
        existing = read_properties(path, errors="replace") if path.is_file() else {}
        missing: dict[str, Any] = {}
        if "server-port" not in existing:
            missing["server-port"] = self.config.port
        if self.config.address and "server-ip" not in existing:
            missing["server-ip"] = self.config.address
        if missing:
            append_properties(path, missing)
            logger.info("Added %s to server.properties of server %s", missing, self.id)

    @property
    def state(self) -> ServerState:
        return self._state

    @property
    def is_active(self) -> bool:
        """True while the server is installing or a server process exists (any state but ``STOPPED``)."""
        return self._state is not ServerState.STOPPED

    @property
    def installed(self) -> bool:
        """The server files are in place (``False`` until the first start of a new server)."""
        return self.config.installed

    @property
    def java_executable(self) -> str:
        """Java used to run the server: the runtime resolved by the last start, else ``java_path``."""
        if self._java_override:
            return self._java_override
        if self.config.java_path == JAVA_AUTO:
            return "java"
        return self.config.java_path

    @property
    def java_runtime(self) -> JavaRuntime | None:
        """Java runtime resolved by the last start (``None`` before, or without a Java manager)."""
        return self._java_runtime

    @property
    def exit_diagnosis(self) -> JavaExitDiagnosis | None:
        """Why the last run died at startup, if it was a Java version problem (reset on :meth:`start`)."""
        return self._exit_diagnosis

    @property
    def operation(self) -> str | None:
        """Name of the operation holding the server (``"backup"``, ``"restore"``, ...), or ``None``.

        While it is set, :meth:`start` raises
        :class:`~mcsc.exceptions.ServerBusyError`. Set by :class:`mcsc.ServerManager`.
        """
        return self._operation

    @property
    def is_busy(self) -> bool:
        return self._operation is not None

    def _check_not_busy(self) -> None:
        if self._operation is not None:
            raise ServerBusyError(f"Server {self.name!r} is busy ({self._operation} in progress)")

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    @property
    def returncode(self) -> int | None:
        """Exit code of the last run, ``None`` if it never ran or is still running."""
        return self._returncode

    # ------------------------------------------------------------ listeners

    def add_output_listener(self, listener: OutputListener) -> None:
        self._output_listeners.append(listener)

    def remove_output_listener(self, listener: OutputListener) -> None:
        self._output_listeners.remove(listener)

    def add_state_listener(self, listener: StateListener) -> None:
        self._state_listeners.append(listener)

    def remove_state_listener(self, listener: StateListener) -> None:
        self._state_listeners.remove(listener)

    def add_event_listener(self, listener: EventListener) -> None:
        """Get :mod:`mcsc.events` (installation finished, Java switched to auto, Java diagnosis)."""
        self._event_listeners.append(listener)

    def remove_event_listener(self, listener: EventListener) -> None:
        self._event_listeners.remove(listener)

    def _notify(self, listeners: list[Callable[..., Any]], *args: Any) -> None:
        for listener in list(listeners):
            try:
                result = listener(self, *args)
                if inspect.isawaitable(result):
                    task = asyncio.ensure_future(result)
                    self._listener_tasks.add(task)
                    task.add_done_callback(partial(self._listener_done, listener))
            except Exception:  # noqa: BLE001 - a listener must not break the server
                logger.exception("Listener %r failed", listener)

    def _listener_done(self, listener: Callable[..., Any], task: asyncio.Future) -> None:
        self._listener_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Listener %r failed", listener, exc_info=error)

    def _set_state(self, state: ServerState) -> None:
        old, self._state = self._state, state
        if old is not state:
            logger.info("Server %s: %s -> %s", self.id, old, state)
            self._notify(self._state_listeners, old, state)

    def _call_in_loop(self, func: Callable[..., Any], *args: Any) -> None:
        """Run ``func`` on the event loop of the last start (listeners expect it), from any thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            func(*args)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            func(*args)
        else:
            loop.call_soon_threadsafe(func, *args)

    def _log(self, message: str) -> None:
        line = f"{LOG_PREFIX} {message}"
        self.output.append(line)
        self._notify(self._output_listeners, line)

    def _console(self, message: str) -> None:
        """Write an mcsc line to the console (thread-safe)."""
        logger.info("Server %s: %s", self.id, message)
        if self._loop is None:
            return  # not started from an event loop: nobody is reading the console
        self._call_in_loop(self._log, message)

    def _emit_event(self, event: ServerEvent) -> None:
        self._call_in_loop(self._notify, self._event_listeners, event)

    def _config_changed(self) -> None:
        if self._on_config_changed is None:
            return
        try:
            self._on_config_changed()
        except Exception:  # noqa: BLE001 - the server can go on, the change is in memory
            logger.exception("Can't save the config of server %s", self.id)

    # ---------------------------------------------------------- installation

    @property
    def eula_path(self) -> Path:
        return self.server_dir / "eula.txt"

    @property
    def eula_accepted(self) -> bool:
        try:
            text = self.eula_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        return re.search(r"^\s*eula\s*=\s*true\s*$", text, re.M | re.I) is not None

    def accept_eula(self) -> None:
        """Accept the Minecraft EULA (https://aka.ms/MinecraftEULA)."""
        self.server_dir.mkdir(parents=True, exist_ok=True)
        self.eula_path.write_text("eula=true\n", encoding="utf-8")

    def install(self, download_url: str, *, accept_eula: bool = False) -> None:
        """Download and set up the server files now. Blocking.

        Sets ``config.installed``. Usually not needed: :meth:`start` installs
        a server created by :meth:`mcsc.ServerManager.create` on its first run.
        """
        logger.info("Installing %r into %s", self, self.path)
        self._install_files(download_url)
        self.config.installed = True
        if accept_eula:
            self.accept_eula()

    def _install_files(
        self,
        download_url: str,
        *,
        cancel: threading.Event | None = None,
        log: Callable[[str], Any] | None = None,
    ) -> None:
        """Download the server files (overwriting earlier ones; other files are left alone)."""
        self.server_dir.mkdir(parents=True, exist_ok=True)
        name = download_url.rsplit("/", 1)[-1] or self.jar_path.name
        download_file(
            download_url,
            self.jar_path,
            progress=ProgressLog(f"Downloading {name}", log) if log else None,
            cancel=cancel,
        )

    def _java_for(
        self,
        version: str,
        *,
        cancel: threading.Event | None = None,
        log: Callable[[str], Any] | None = None,
    ) -> str:
        """Java executable able to run ``version`` (configured one if compatible, else managed). Blocking.

        Doesn't change the config: used by installers (e.g. Forge on version change).
        """
        if self.java is None:
            return self.java_executable
        required = self.java.requirement(version, self.config.server_type).major
        if self.config.java_path != JAVA_AUTO:
            runtime = probe_java(self.config.java_path)
            if runtime is not None and java_satisfies(runtime.major, required):
                return str(runtime.path)
        return str(self._ensure_java(required, cancel=cancel, log=log).path)

    def _ensure_java(
        self,
        required: int,
        *,
        cancel: threading.Event | None = None,
        log: Callable[[str], Any] | None = None,
    ) -> JavaRuntime:
        """Managed runtime for Java ``required``, downloaded if missing (:class:`JavaNotInstalledError` if it can't be)."""
        assert self.java is not None
        try:
            return self.java.ensure(required, cancel=cancel, log=log)
        except DownloadError as e:
            raise JavaNotInstalledError(
                f"Java {required} is needed and couldn't be downloaded: {e}", required=required
            ) from e

    # -------------------------------------------------------- version change

    CHANGE_VERSION_FREE_SPACE: ClassVar[int] = 100 * 1024 * 1024
    """Free disk space (bytes) required to change version (download of the new files)."""

    CHANGE_VERSION_ATOMIC: ClassVar[bool] = True
    """A failed :meth:`change_version` leaves the files exactly as they were.

    ``False`` for Forge (the installer rewrites many files): a failed change
    can only be fully undone by restoring a backup.
    """

    @property
    def _new_jar_path(self) -> Path:
        return self.jar_path.with_name(self.jar_path.name + ".new")

    @property
    def _old_jar_path(self) -> Path:
        return self.jar_path.with_name(self.jar_path.name + ".old")

    def _prepare_version_change(self, version: str) -> None:
        """Get what :meth:`_apply_version_change` needs before anything is changed (e.g. Java)."""

    def change_version(self, download_url: str, version: str) -> None:
        """Replace the server files with those of ``version``, keeping world and config. Blocking.

        Vanilla/Paper/Fabric: the new jar is downloaded next to the current one
        and swapped in only once complete; on failure the old jar is put back.
        On failure ``config.version`` is unchanged. The world is upgraded by
        Minecraft itself on the next start.

        Prefer :meth:`mcsc.ServerManager.change_version`, which also backs up,
        holds the busy lock, saves the registry and survives interruptions.
        """
        self._prepare_version_change(version)
        self._apply_version_change(download_url, version)
        self._commit_version_change()

    def _check_can_change_version(self) -> None:
        if self.is_active:
            raise ServerRunningError(
                f"Can't change version of server {self.name!r} while it's {self.state}"
            )

    def _apply_version_change(self, download_url: str, version: str) -> None:
        """Install ``version`` and set ``config.version``, keeping what :meth:`_rollback_version_change` needs."""
        self._check_can_change_version()
        logger.info("Changing %r to version %s", self, version)
        jar, new, old = self.jar_path, self._new_jar_path, self._old_jar_path
        old.unlink(missing_ok=True)
        try:
            download_file(download_url, new)
            if jar.exists():
                os.replace(jar, old)
            os.replace(new, jar)
        except BaseException:
            self._rollback_version_change()
            raise
        self.config.version = version

    def _commit_version_change(self) -> None:
        """Drop the copies kept for a rollback."""
        self._old_jar_path.unlink(missing_ok=True)

    def _rollback_version_change(self) -> None:
        """Put back the files saved by :meth:`_apply_version_change` (``config.version`` is untouched)."""
        new = self._new_jar_path
        new.unlink(missing_ok=True)
        new.with_name(new.name + ".part").unlink(missing_ok=True)
        if self._old_jar_path.exists():
            os.replace(self._old_jar_path, self.jar_path)

    # ------------------------------------------------------------- lifecycle

    def build_command(self) -> list[str]:
        """Command line that launches the server."""
        ram = self.config.ram_gb
        return [
            self.java_executable,
            f"-Xmx{ram}G",
            f"-Xms{ram}G",
            *self.config.jvm_args,
            "-jar",
            str(self.jar_path),
            "nogui",
        ]

    async def start(self) -> None:
        """Install the server if needed, resolve Java, spawn the process and return.

        Returns once the process is spawned. The installation (first start)
        and Java downloads run in a worker thread, in the ``INSTALLING``
        state; :meth:`stop` cancels them (:class:`InstallCancelledError` is
        then raised here). If they fail the server goes back to ``STOPPED``
        (still not installed: the next start retries) and the error is raised.

        Raises :class:`ServerBusyError`, :class:`ServerRunningError`,
        :class:`EulaNotAcceptedError`, :class:`JavaNotFoundError`,
        :class:`IncompatibleJavaError`, :class:`UnsupportedPlatformError`,
        :class:`DownloadError`, :class:`InstallError`,
        :class:`InsufficientDiskSpaceError` or :class:`InstallCancelledError`.
        """
        self._check_not_busy()
        if self.is_active:
            raise ServerRunningError(f"Server {self.name!r} is already {self.state}")
        if not self.eula_accepted:
            raise EulaNotAcceptedError(f"EULA not accepted for server {self.name!r}")
        self.output.clear()
        self._exit_diagnosis = None
        self._java_retried = False
        await self._launch()

    async def _launch(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._returncode = None
        self._exited = asyncio.Event()
        self._java_override = None
        self._java_runtime = None
        needs_install = not self.config.installed
        self._set_state(ServerState.INSTALLING if needs_install else ServerState.STARTING)
        try:
            if needs_install or self.java is not None:
                cancel = self._cancel = threading.Event()
                try:
                    await asyncio.to_thread(self._prepare, cancel)
                except asyncio.CancelledError:
                    cancel.set()
                    raise
                finally:
                    self._cancel = None
                if cancel.is_set():
                    raise InstallCancelledError(f"Start of server {self.name!r} cancelled")

            self._write_missing_network_properties()
            command = self.build_command()
            self._set_state(ServerState.STARTING)
            logger.info("Starting %r: %s", self, command)
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=self.server_dir,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    limit=_STREAM_LIMIT,
                    creationflags=NO_WINDOW_FLAGS,
                )
            except FileNotFoundError as e:
                raise JavaNotFoundError(f"Java executable not found: {command[0]!r}") from e
        except BaseException:
            self._finish(None)
            raise

        reader = asyncio.create_task(self._read_output(self._process))
        self._tasks = [
            reader,
            asyncio.create_task(self.monitor.run(self._process.pid)),
            asyncio.create_task(self._watch(self._process, reader)),
        ]

    # ---------------------------------------------------- first-start setup

    def _prepare(self, cancel: threading.Event) -> None:
        """Resolve Java and install the server files. Runs in a worker thread."""
        install = not self.config.installed
        started = time.monotonic()
        try:
            if self.java is not None:
                self._prepare_java(cancel)
            if install:
                self._install_on_first_start(cancel)
        except BaseException as e:
            error: BaseException = e
            if cancel.is_set() and not isinstance(e, InstallCancelledError):
                error = InstallCancelledError(f"Start of server {self.name!r} cancelled")
                error.__cause__ = e
            if isinstance(error, InstallCancelledError):
                self._console("Installation cancelled" if install else "Start cancelled")
            else:
                self._console(f"{'Installation' if install else 'Start'} failed: {e}")
            if install:
                self._emit_event(
                    ServerInstalled(
                        False,
                        time.monotonic() - started,
                        self.config.server_type,
                        self.version,
                        error,
                    )
                )
            if error is e:
                raise
            raise error from e
        if install:
            self._emit_event(
                ServerInstalled(
                    True, time.monotonic() - started, self.config.server_type, self.version
                )
            )

    def _install_on_first_start(self, cancel: threading.Event) -> None:
        if self.catalog is None:
            raise ServerNotInstalledError(
                f"Server {self.name!r} is not installed and there is no version catalog to install it"
            )
        url = self.catalog.download_url(self.config.server_type, self.version)
        self._console(f"Installing {self.config.server_type.label} {self.version}…")
        self._install_files(url, cancel=cancel, log=self._console)
        if cancel.is_set():
            raise InstallCancelledError(f"Installation of server {self.name!r} cancelled")
        self.config.installed = True
        self._config_changed()
        self._console("Installation complete")

    def _use_java(self, runtime: JavaRuntime) -> None:
        self._java_runtime = runtime
        self._java_override = str(runtime.path)
        vendor = "Temurin" if runtime.managed else (runtime.vendor or "Java")
        self._console(f"Using Java {runtime.major} ({vendor} {runtime.version})")

    def _prepare_java(self, cancel: threading.Event) -> None:
        """Pick the Java for this start, moving a non-working configured Java to ``auto``."""
        assert self.java is not None
        requirement = self.java.requirement(self.version, self.config.server_type)
        required = requirement.major
        previous = self.config.java_path
        switched = False
        if previous != JAVA_AUTO:
            runtime = probe_java(previous)
            if runtime is not None and java_satisfies(runtime.major, required):
                if required <= 8 < runtime.major:
                    self._console(
                        f"Warning: Minecraft {requirement.minecraft_version} is made for Java 8, "
                        f"{previous} is Java {runtime.major}: it may not work"
                    )
                self._use_java(runtime)
                return
            found = runtime.major if runtime is not None else None
            try:
                self.java.platform()
            except UnsupportedPlatformError as e:
                raise self._java_error(previous, found, required) from e
            if found is None:
                self._console(
                    f"Java {previous!r} not found: switching to automatic Java "
                    f"(Minecraft {requirement.minecraft_version} requires Java {required})"
                )
            else:
                self._console(
                    f"Java {found} ({runtime.path}) is not compatible with Minecraft "
                    f"{requirement.minecraft_version} (requires Java {required}): "
                    "switching to automatic Java"
                )
            self.config.java_path = JAVA_AUTO
            self._config_changed()
            switched = True
            self._emit_event(
                JavaSwitchedToAuto(
                    JavaSwitchReason.MISSING if found is None else JavaSwitchReason.INCOMPATIBLE,
                    required,
                    found,
                    previous,
                )
            )

        runtime = self.java.find(required)
        if runtime is None:
            if self._state is ServerState.STARTING:
                self._call_in_loop(self._set_state, ServerState.INSTALLING)
            try:
                runtime = self._ensure_java(required, cancel=cancel, log=self._console)
            except UnsupportedPlatformError as e:
                if not switched:
                    raise
                # No automatic Java here after all: keep the user's setting.
                self.config.java_path = previous
                self._config_changed()
                probed = probe_java(previous)
                raise self._java_error(previous, probed.major if probed else None, required) from e
        self._use_java(runtime)

    def _java_error(self, path: str, found: int | None, required: int) -> Exception:
        if found is None:
            return JavaNotFoundError(
                f"Java {path!r} not found and there is no automatic Java for this system: "
                f"set the path of a Java {required}+ executable"
            )
        return IncompatibleJavaError(
            f"Java {found} ({path}) is too old: Minecraft {self.version} requires Java "
            f"{required}+ and there is no automatic Java for this system",
            required=required,
            found=found,
            path=path,
        )

    def _terminate_installer(self) -> None:
        process = self._installer_process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass

    def _cancel_preparation(self) -> bool:
        """Cancel a running installation/Java download; ``False`` if none is running."""
        cancel = self._cancel
        if cancel is None or self._process is not None:
            return False
        cancel.set()
        self._terminate_installer()
        return True

    async def _read_output(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        while True:
            try:
                raw = await process.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                continue  # line too long: drop it
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            self.output.append(line)
            if self._state is ServerState.STARTING and READY_PATTERN.search(line):
                self._set_state(ServerState.RUNNING)
            self._notify(self._output_listeners, line)

    async def _watch(self, process: asyncio.subprocess.Process, reader: asyncio.Task) -> None:
        returncode = await process.wait()
        await asyncio.gather(reader, return_exceptions=True)
        logger.info("Server %s exited with code %s", self.id, returncode)
        retry = False
        if returncode not in (0, None) and self._state is ServerState.STARTING:
            retry = self._diagnose_exit()
        self._finish(returncode)
        if retry:
            self._java_retried = True
            try:
                await self._launch()
            except Exception as e:  # noqa: BLE001 - reported in the console and the log
                logger.exception("Restart of %r with automatic Java failed", self)
                self._log(f"Restart with automatic Java failed: {e}")

    def _diagnose_exit(self) -> bool:
        """Look for an ``UnsupportedClassVersionError``; ``True`` to restart with automatic Java."""
        required = diagnose_java_error(self.output)
        if required is None:
            return False
        previous = self.config.java_path
        retry = self.java is not None and previous != JAVA_AUTO and not self._java_retried
        if retry:
            found = self._java_runtime.major if self._java_runtime else None
            self._log(
                f"The server needs Java {required}: switching to automatic Java and restarting"
            )
            self.config.java_path = JAVA_AUTO
            self._config_changed()
            self._notify(
                self._event_listeners,
                JavaSwitchedToAuto(
                    JavaSwitchReason.CLASS_VERSION, required, found, previous, restarting=True
                ),
            )
        else:
            self._log(f"The server needs Java {required} or newer")
        self._exit_diagnosis = JavaExitDiagnosis(required, retry)
        self._notify(self._event_listeners, self._exit_diagnosis)
        return retry

    def _finish(self, returncode: int | None) -> None:
        self._returncode = returncode
        self._process = None
        self.monitor.stop()
        self._set_state(ServerState.STOPPED)
        if self._exited is not None:
            self._exited.set()

    async def wait(self) -> int | None:
        """Wait for the server process to exit; returns its exit code."""
        if self._exited is not None:
            await self._exited.wait()
        return self._returncode

    async def send_command(self, command: str) -> None:
        """Write a console command to the server.

        Raises :class:`ValueError` if ``command`` has more than one line: each
        line would run as a separate command.
        """
        command = command.strip()
        if "\n" in command or "\r" in command:
            raise ValueError("A command must be a single line")
        process = self._process
        if process is None or process.stdin is None:
            raise ServerNotRunningError(f"Server {self.name!r} is not running")
        if command == self.STOP_COMMAND:
            self._set_state(ServerState.STOPPING)
        process.stdin.write((command + "\n").encode())
        await process.stdin.drain()

    async def stop(self, timeout: float | None = 60) -> int | None:
        """Gracefully stop the server, killing it if it doesn't exit within ``timeout`` seconds.

        While ``INSTALLING`` the downloads and installer are cancelled
        (partial files removed) and the server stays not installed.
        """
        if not self.is_active:
            raise ServerNotRunningError(f"Server {self.name!r} is not running")
        if self._cancel_preparation():
            self._set_state(ServerState.STOPPING)
            return await self.wait()
        if self._state is not ServerState.STOPPING:
            try:
                await self.send_command(self.STOP_COMMAND)
            except (ConnectionError, ServerNotRunningError):
                pass  # already exiting
        try:
            return await asyncio.wait_for(self.wait(), timeout)
        except TimeoutError:
            logger.warning("Server %s did not stop within %ss, killing it", self.id, timeout)
            return await self.kill()

    async def kill(self) -> int | None:
        """Terminate the server process immediately (or cancel the installation)."""
        if self._cancel_preparation():
            self._set_state(ServerState.STOPPING)
            return await self.wait()
        process = self._process
        if process is None:
            raise ServerNotRunningError(f"Server {self.name!r} is not running")
        self._set_state(ServerState.STOPPING)
        try:
            process.kill()
        except ProcessLookupError:
            pass
        return await self.wait()

    async def restart(self, timeout: float | None = 60) -> None:
        if self.is_active:
            await self.stop(timeout)
        await self.start()

    # --------------------------------------------------------- config files

    def config_file_path(self, name: str) -> Path:
        """Absolute path of a file inside :attr:`server_dir`."""
        root = self.server_dir.resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"{name!r} is outside the server folder")
        return path

    def available_config_files(self) -> list[str]:
        """Editable config files (from :attr:`CONFIG_FILES`) that currently exist."""
        return [name for name in self.CONFIG_FILES if self.config_file_path(name).is_file()]

    def read_config(self, name: str) -> Any:
        """Read a config file; format chosen by extension (.properties, .yml, .json)."""
        return read_config_file(self.config_file_path(name))

    def write_config(self, name: str, data: Any) -> None:
        write_config_file(self.config_file_path(name), data)
        logger.info("Saved %s for server %s", name, self.id)

    @property
    def has_server_properties(self) -> bool:
        return self.config_file_path("server.properties").is_file()

    def read_properties(self) -> dict[str, str]:
        """``server.properties`` as a dict (``{}`` if not generated yet)."""
        if not self.has_server_properties:
            return {}
        return self.read_config("server.properties")

    def write_properties(self, values: dict[str, Any]) -> None:
        self.write_config("server.properties", values)

    # --------------------------------------------------------- mods/plugins

    @property
    def addons_dir(self) -> Path | None:
        """Folder of the mods/plugins (may not exist yet), ``None`` if the server type has none."""
        return None

    @property
    def supports_addons(self) -> bool:
        """The server type loads mods or plugins (see :attr:`addon_kind`)."""
        return self.addon_kind is not None and self.addons_dir is not None

    def _require_addons_dir(self) -> Path:
        folder = self.addons_dir
        if self.addon_kind is None or folder is None:
            raise AddonsNotSupportedError(
                f"{self.config.server_type.label} servers don't support mods or plugins"
            )
        return folder

    def _check_can_change_addons(self) -> None:
        self._check_not_busy()
        if self.is_active:
            raise ServerRunningError(
                f"Can't change the {self.addon_kind}s of server {self.name!r} "
                f"while it's {self.state}"
            )

    def list_addons(self) -> list[Addon]:
        """Installed mods/plugins (``.jar`` files in :attr:`addons_dir`), by file name.

        ``[]`` if the folder doesn't exist yet (servers create it on their
        first start). Raises :class:`AddonsNotSupportedError` (e.g. Vanilla).
        """
        return _addons.list_addons(self._require_addons_dir())

    def add_addon(self, source: str | os.PathLike[str], *, overwrite: bool = False) -> Addon:
        """Copy the mod/plugin ``.jar`` ``source`` into :attr:`addons_dir`. Blocking.

        The folder is created if missing; the copy is atomic (no partial
        ``.jar`` on failure). Changes take effect on the next start.

        Raises :class:`AddonsNotSupportedError`, :class:`ServerBusyError`,
        :class:`ServerRunningError` (server not stopped),
        :class:`InvalidAddonError`, :class:`AddonExistsError` (same file name
        installed and ``overwrite`` is ``False``), :class:`FileNotFoundError`
        or :class:`OSError`.
        """
        folder = self._require_addons_dir()
        self._check_can_change_addons()
        return _addons.copy_addon(source, folder, overwrite=overwrite)

    def remove_addon(self, filename: str) -> None:
        """Delete the mod/plugin ``filename`` (a file name from :meth:`list_addons`).

        Only the ``.jar`` is deleted: plugin data folders are kept.

        Raises :class:`AddonsNotSupportedError`, :class:`ServerBusyError`,
        :class:`ServerRunningError`, :class:`InvalidAddonError` (name with
        folders or ``..``), :class:`AddonNotFoundError` or :class:`OSError`
        (e.g. file locked).
        """
        folder = self._require_addons_dir()
        self._check_can_change_addons()
        _addons.delete_addon(folder, filename)
