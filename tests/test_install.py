"""Install on first start, automatic Java and moving existing servers to it."""

import asyncio
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from conftest import FAKE_SERVER
from java_helpers import FakeAdoptium, install_fake_runtime, make_fake_java, offline_requirements

from mcsc import (
    LOG_PREFIX,
    DownloadError,
    ForgeServer,
    IncompatibleJavaError,
    InstallCancelledError,
    InstallError,
    JavaExitDiagnosis,
    JavaManager,
    JavaNotFoundError,
    JavaNotInstalledError,
    JavaSwitchedToAuto,
    JavaSwitchReason,
    MinecraftServer,
    ServerConfig,
    ServerInstalled,
    ServerManager,
    ServerNotInstalledError,
    ServerState,
    ServerType,
    UnsupportedPlatformError,
    VersionCatalog,
)

FORGE = "1.20.6-50.1.39"


async def wait_for_state(server, state, timeout=10):
    async def _poll():
        while server.state is not state:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_poll(), timeout)


async def wait_until(predicate, timeout=10):
    async def _poll():
        while not predicate():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_poll(), timeout)


class Launches:
    """Records the Java each start would use; runs tests/fake_server.py instead."""

    def __init__(self):
        self.java: list[str] = []
        self.crash_with: set[str] = set()

    def build_command(self, server):
        java = server.java_executable
        self.java.append(java)
        args = ["--class-version-error"] if java in self.crash_with else []
        return [sys.executable, "-u", str(FAKE_SERVER), *args]


@pytest.fixture
def launches(monkeypatch):
    launches = Launches()
    def build_command(self):
        return launches.build_command(self)

    monkeypatch.setattr(MinecraftServer, "build_command", build_command)
    monkeypatch.setattr(ForgeServer, "build_command", build_command)
    return launches


class JarDownloads:
    def __init__(self):
        self.urls: list[str] = []
        self.fail: BaseException | None = None
        self.gate: threading.Event | None = None
        self.started = threading.Event()

    def __call__(self, url, destination, *, progress=None, cancel=None, **_):
        self.urls.append(url)
        self.started.set()
        destination = Path(destination)
        part = destination.with_name(destination.name + ".part")
        part.write_bytes(b"half")
        try:
            if self.gate is not None:
                while not self.gate.wait(0.02):
                    if cancel is not None and cancel.is_set():
                        raise InstallCancelledError("cancelled")
            if self.fail is not None:
                error, self.fail = self.fail, None
                raise error
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        if progress is not None:
            progress(0, 3)
            progress(3, 3)
        part.write_bytes(b"jar")
        os.replace(part, destination)
        return destination


@pytest.fixture
def jar_downloads(monkeypatch):
    downloads = JarDownloads()
    monkeypatch.setattr("mcsc.servers.base.download_file", downloads)
    monkeypatch.setattr("mcsc.servers.forge.download_file", downloads)
    return downloads


@pytest.fixture
def java_dir(tmp_path):
    return tmp_path / "java"


@pytest.fixture
def manager(tmp_path, catalog, java_dir):
    java = JavaManager(java_dir, requirements=offline_requirements())
    return ServerManager(tmp_path / "servers", catalog=catalog, java=java)


def registry(manager, server) -> dict:
    return json.loads(manager.registry_file.read_text(encoding="utf-8"))[server.id]


def record(server):
    """Collect states, console lines and events of ``server``."""
    seen = {"states": [], "lines": [], "events": []}
    server.add_state_listener(lambda srv, old, new: seen["states"].append(new))
    server.add_output_listener(lambda srv, line: seen["lines"].append(line))
    server.add_event_listener(lambda srv, event: seen["events"].append(event))
    return seen


def mcsc_lines(seen) -> list[str]:
    return [line for line in seen["lines"] if line.startswith(LOG_PREFIX)]


# ------------------------------------------------------- install on first start


def test_create_is_instant(manager, jar_downloads):
    server = manager.create("Survival", "1.21.4", ServerType.PAPER, accept_eula=True)

    assert jar_downloads.urls == []
    assert not server.installed
    assert server.eula_accepted
    assert server.path.is_dir()
    assert not server.jar_path.exists()
    assert server.config.java_path == "auto"
    assert registry(manager, server)["installed"] is False

    reloaded = ServerManager(manager.servers_dir, catalog=manager.catalog)
    reloaded.load()
    assert not reloaded.get(server.id).installed


async def test_first_start_installs_then_runs(manager, jar_downloads, launches, java_dir):
    runtime = install_fake_runtime(java_dir, 21)
    server = manager.create("Survival", "1.21.4", ServerType.PAPER, accept_eula=True)
    seen = record(server)

    await server.start()
    await wait_for_state(server, ServerState.RUNNING)

    assert seen["states"][:3] == [ServerState.INSTALLING, ServerState.STARTING, ServerState.RUNNING]
    assert jar_downloads.urls == ["https://example.invalid/paper.jar"]
    assert server.jar_path.read_bytes() == b"jar"
    assert server.installed
    assert registry(manager, server)["installed"] is True
    assert launches.java == [str(runtime)]
    assert server.java_runtime.major == 21
    assert mcsc_lines(seen) == [
        "[MCSC] Using Java 21 (Temurin 21.0.5+11)",
        "[MCSC] Installing Paper 1.21.4…",
        "[MCSC] Downloading paper.jar… 0% (0.0/0.0 MB)",
        "[MCSC] Downloading paper.jar… 100% (0.0/0.0 MB)",
        "[MCSC] Installation complete",
    ]
    (installed,) = seen["events"]
    assert isinstance(installed, ServerInstalled)
    assert installed.success and installed.version == "1.21.4"
    assert installed.server_type is ServerType.PAPER

    await server.stop(timeout=10)
    seen["states"].clear()
    await server.start()
    await wait_for_state(server, ServerState.RUNNING)
    assert ServerState.INSTALLING not in seen["states"]
    assert len(jar_downloads.urls) == 1
    await server.stop(timeout=10)


async def test_stop_while_installing_cancels(manager, jar_downloads, launches, java_dir):
    install_fake_runtime(java_dir, 21)
    jar_downloads.gate = threading.Event()
    server = manager.create("Slow", "1.21.4", accept_eula=True)
    seen = record(server)

    start = asyncio.create_task(server.start())
    assert await asyncio.to_thread(jar_downloads.started.wait, 5)
    assert server.state is ServerState.INSTALLING
    assert server.is_active

    await server.stop(timeout=10)
    with pytest.raises(InstallCancelledError):
        await start

    assert server.state is ServerState.STOPPED
    assert not server.installed
    assert list(server.path.glob("*.part")) == []
    assert not server.jar_path.exists()
    assert launches.java == []
    assert "[MCSC] Installation cancelled" in server.output
    (event,) = seen["events"]
    assert not event.success and isinstance(event.error, InstallCancelledError)


async def test_failed_install_can_be_retried(manager, jar_downloads, launches, java_dir):
    install_fake_runtime(java_dir, 21)
    jar_downloads.fail = DownloadError("network down")
    server = manager.create("Flaky", "1.21.4", accept_eula=True)

    with pytest.raises(DownloadError):
        await server.start()
    assert server.state is ServerState.STOPPED
    assert not server.installed
    assert "[MCSC] Installation failed: network down" in server.output

    await server.start()
    await wait_for_state(server, ServerState.RUNNING)
    assert server.installed
    await server.stop(timeout=10)


async def test_two_servers_download_java_once(
    tmp_path, catalog, monkeypatch, jar_downloads, launches
):
    adoptium = FakeAdoptium(tmp_path)
    adoptium.gate = threading.Event()
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    manager = ServerManager(tmp_path / "servers", catalog=catalog, java=java)
    first = manager.create("One", "1.21.4", accept_eula=True)
    second = manager.create("Two", "1.21.4", accept_eula=True)

    tasks = [asyncio.create_task(first.start())]
    assert await asyncio.to_thread(adoptium.started.wait, 5)
    tasks.append(asyncio.create_task(second.start()))
    await wait_until(lambda: "[MCSC] Waiting for the download of Java 21…" in second.output)
    adoptium.gate.set()
    await asyncio.gather(*tasks)
    await wait_for_state(first, ServerState.RUNNING)
    await wait_for_state(second, ServerState.RUNNING)

    assert len(adoptium.downloads) == 1
    assert launches.java[0] == launches.java[1]
    assert any(line.startswith("[MCSC] Downloading Java 21 (Temurin") for line in first.output)
    await manager.stop_all(timeout=10)


async def test_operations_refused_until_installed(manager, tmp_path):
    server = manager.create("New", "1.21.4", accept_eula=True)
    with pytest.raises(ServerNotInstalledError):
        manager.backup(server)
    with pytest.raises(ServerNotInstalledError):
        await manager.backup_async(server)
    with pytest.raises(ServerNotInstalledError):
        manager.export(server, tmp_path / "x.zip")
    with pytest.raises(ServerNotInstalledError):
        manager.change_version(server, "1.8.9")


def test_cleanup_removes_partial_downloads(manager, java_dir):
    server = manager.create("New", "1.21.4")
    part = server.path / "server.jar.part"
    part.write_bytes(b"half")
    install_fake_runtime(java_dir, 21)
    (java_dir / "temurin-17.part").mkdir()

    removed = manager.cleanup_temporary_files()

    assert part in removed
    assert java_dir / "temurin-17.part" in removed
    assert (java_dir / "temurin-21").is_dir()


# ----------------------------------------------------------------------- forge


@pytest.fixture
def forge_catalog(tmp_path):
    return VersionCatalog(
        data={
            ServerType.FORGE: {
                FORGE: "https://example.invalid/forge-new.jar",
                "1.20.1-47.3.0": "https://example.invalid/forge-old.jar",
            }
        }
    )


async def test_forge_first_start_shows_installer_output(
    tmp_path, forge_catalog, java_dir, jar_downloads, launches, monkeypatch
):
    monkeypatch.setenv("FAKE_FORGE_VERSION", FORGE)
    fake_java = make_fake_java(tmp_path / "jdk21", 21)
    manager = ServerManager(
        tmp_path / "servers",
        catalog=forge_catalog,
        java=JavaManager(java_dir, requirements=offline_requirements()),
    )
    server = manager.create(
        "Forge", FORGE, ServerType.FORGE, accept_eula=True, java_path=str(fake_java)
    )

    await server.start()
    await wait_for_state(server, ServerState.RUNNING)

    lines = list(server.output)
    assert "[MCSC] Running the Forge installer…" in lines
    assert "[MCSC] Installing server" in lines
    assert "[MCSC] The server installed successfully" in lines
    assert launches.java == [str(fake_java.resolve())]
    assert server.installed
    await server.stop(timeout=10)


async def test_forge_installer_failure(
    tmp_path, forge_catalog, java_dir, jar_downloads, launches, monkeypatch
):
    monkeypatch.setenv("FAKE_FORGE_FAIL", "1")
    fake_java = make_fake_java(tmp_path / "jdk21", 21)
    manager = ServerManager(
        tmp_path / "servers",
        catalog=forge_catalog,
        java=JavaManager(java_dir, requirements=offline_requirements()),
    )
    server = manager.create(
        "Forge", FORGE, ServerType.FORGE, accept_eula=True, java_path=str(fake_java)
    )

    with pytest.raises(InstallError, match="Something broke"):
        await server.start()
    assert not server.installed
    assert server.state is ServerState.STOPPED
    assert launches.java == []


def test_forge_change_version_uses_java_of_target(
    tmp_path, forge_catalog, java_dir, jar_downloads, monkeypatch
):
    runtime = install_fake_runtime(java_dir, 21)
    manager = ServerManager(
        tmp_path / "servers",
        catalog=forge_catalog,
        java=JavaManager(java_dir, requirements=offline_requirements()),
    )
    config = ServerConfig(name="Forge", version="1.20.1-47.3.0", server_type=ServerType.FORGE)
    server = manager.register(config)
    server.server_dir.mkdir(parents=True)
    used = []

    def run_installer(self, **_):
        used.append(self.java_executable)
        lib = self.server_dir / "libraries/net/minecraftforge/forge" / FORGE
        lib.mkdir(parents=True, exist_ok=True)
        for name in ("win_args.txt", "unix_args.txt"):
            (lib / name).write_text("args")

    monkeypatch.setattr(ForgeServer, "_run_installer", run_installer)
    manager.change_version(server, FORGE, backup=False)

    assert used == [str(runtime)]
    assert server.version == FORGE
    assert server._java_override is None


# ------------------------------------------- existing servers (D2): Java checks


async def start_running(server):
    await server.start()
    await wait_for_state(server, ServerState.RUNNING)


async def test_compatible_java_is_kept(manager, launches, tmp_path, java_dir):
    install_fake_runtime(java_dir, 21)
    fake_java = make_fake_java(tmp_path / "jdk21", 21)
    server = manager.register(
        ServerConfig(name="Old", version="1.21.4", java_path=str(fake_java))
    )
    server.accept_eula()
    seen = record(server)

    await start_running(server)

    assert server.config.java_path == str(fake_java)
    assert launches.java == [str(fake_java.resolve())]
    assert seen["events"] == []
    assert mcsc_lines(seen) == ["[MCSC] Using Java 21 (Fake Vendor 21.0.1+1)"]
    await server.stop(timeout=10)


@pytest.mark.parametrize("problem", ["missing", "old"])
async def test_broken_java_switches_to_auto(manager, launches, tmp_path, java_dir, problem):
    runtime = install_fake_runtime(java_dir, 21)
    if problem == "missing":
        java_path = str(tmp_path / "gone" / "java.exe")
    else:
        java_path = str(make_fake_java(tmp_path / "jdk17", 17))
    server = manager.register(ServerConfig(name="Old", version="1.21.4", java_path=java_path))
    server.accept_eula()
    seen = record(server)

    await start_running(server)

    assert server.config.java_path == "auto"
    assert registry(manager, server)["java_path"] == "auto"
    assert launches.java == [str(runtime)]
    (event,) = seen["events"]
    assert isinstance(event, JavaSwitchedToAuto)
    assert event.required == 21
    assert event.previous_java_path == java_path
    if problem == "missing":
        assert event.reason is JavaSwitchReason.MISSING and event.found is None
        assert any("not found: switching to automatic Java" in line for line in server.output)
    else:
        assert event.reason is JavaSwitchReason.INCOMPATIBLE and event.found == 17
        assert any(
            "is not compatible with Minecraft 1.21.4 (requires Java 21): "
            "switching to automatic Java" in line
            for line in server.output
        )
    await server.stop(timeout=10)


async def test_java8_server_with_newer_java_only_warns(manager, launches, tmp_path, java_dir):
    fake_java = make_fake_java(tmp_path / "jdk17", 17)
    server = manager.register(ServerConfig(name="Old", version="1.8.9", java_path=str(fake_java)))
    server.accept_eula()

    await start_running(server)

    assert server.config.java_path == str(fake_java)
    assert any("is made for Java 8" in line for line in server.output)
    await server.stop(timeout=10)


async def test_class_version_error_restarts_once_with_auto(manager, launches, tmp_path, java_dir):
    runtime = install_fake_runtime(java_dir, 21)
    fake_java = make_fake_java(tmp_path / "jdk21", 21)
    launches.crash_with.add(str(fake_java.resolve()))
    server = manager.register(ServerConfig(name="Old", version="1.21.4", java_path=str(fake_java)))
    server.accept_eula()
    seen = record(server)

    await server.start()
    await wait_until(lambda: len(launches.java) == 2)
    await wait_for_state(server, ServerState.RUNNING)

    assert launches.java == [str(fake_java.resolve()), str(runtime)]
    assert server.config.java_path == "auto"
    assert registry(manager, server)["java_path"] == "auto"
    switched, diagnosis = seen["events"]
    assert switched == JavaSwitchedToAuto(
        JavaSwitchReason.CLASS_VERSION, 21, 21, str(fake_java), restarting=True
    )
    assert diagnosis == JavaExitDiagnosis(21, True)
    assert server.exit_diagnosis == diagnosis
    assert any("UnsupportedClassVersionError" in line for line in server.output)
    await server.stop(timeout=10)


async def test_class_version_error_on_auto_does_not_loop(manager, launches, java_dir):
    runtime = install_fake_runtime(java_dir, 21)
    launches.crash_with.add(str(runtime))
    server = manager.register(ServerConfig(name="Auto", version="1.21.4"))
    server.accept_eula()

    await server.start()
    assert await server.wait() == 1
    await asyncio.sleep(0.3)

    assert launches.java == [str(runtime)]
    assert server.state is ServerState.STOPPED
    assert server.exit_diagnosis == JavaExitDiagnosis(21, False)
    assert "[MCSC] The server needs Java 21 or newer" in server.output


async def test_no_automatic_java_keeps_configured_path(manager, launches, tmp_path, monkeypatch):
    def unsupported():
        raise UnsupportedPlatformError("no Temurin here")

    monkeypatch.setattr(JavaManager, "platform", staticmethod(unsupported))
    missing = str(tmp_path / "gone" / "java.exe")
    server = manager.register(ServerConfig(name="Old", version="1.21.4", java_path=missing))
    server.accept_eula()

    with pytest.raises(JavaNotFoundError):
        await server.start()
    assert server.config.java_path == missing

    old = str(make_fake_java(tmp_path / "jdk17", 17))
    server.config.java_path = old
    with pytest.raises(IncompatibleJavaError) as info:
        await server.start()
    assert (info.value.required, info.value.found) == (21, 17)
    assert server.config.java_path == old
    assert server.state is ServerState.STOPPED
    assert launches.java == []


async def test_java_download_failure(tmp_path, catalog, monkeypatch, jar_downloads, launches):
    adoptium = FakeAdoptium(tmp_path)
    java = adoptium.manager(tmp_path / "java", monkeypatch)

    def offline(url, params):
        raise DownloadError("offline")

    monkeypatch.setattr(java, "_fetch", offline)
    manager = ServerManager(tmp_path / "servers", catalog=catalog, java=java)
    server = manager.create("Offline", "1.21.4", accept_eula=True)

    with pytest.raises(JavaNotInstalledError) as info:
        await server.start()
    assert info.value.required == 21
    assert server.state is ServerState.STOPPED
    assert not server.installed
    assert jar_downloads.urls == []
    assert launches.java == []
