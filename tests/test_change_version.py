import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest

from mcsc import (
    BackupError,
    BackupKind,
    DownloadError,
    ForgeServer,
    InstallError,
    InsufficientDiskSpaceError,
    ServerBusyError,
    ServerConfig,
    ServerManager,
    ServerRunningError,
    ServerType,
    VersionCatalog,
    VersionNotFoundError,
)
from mcsc.manager import VERSION_CHANGE_MARKER

FORGE_OLD = "1.20.1-47.3.0"
FORGE_NEW = "1.20.1-47.4.0"


@pytest.fixture
def catalog() -> VersionCatalog:
    return VersionCatalog(
        data={
            ServerType.VANILLA: {
                "1.20.4": "https://example.invalid/vanilla-1.20.4.jar",
                "1.21.4": "https://example.invalid/vanilla-1.21.4.jar",
                "1.21.5": "https://example.invalid/vanilla-1.21.5.jar",
            },
            ServerType.FORGE: {
                FORGE_OLD: "https://example.invalid/forge-old.jar",
                FORGE_NEW: "https://example.invalid/forge-new.jar",
            },
        }
    )


def populate(root: Path) -> None:
    files = {
        "server.jar": b"old jar",
        "server.properties": b"motd=hello\n",
        "eula.txt": b"eula=true\n",
        "ops.json": b"[]",
        "whitelist.json": b"[]",
        "world/level.dat": os.urandom(256),
        "world/region/r.0.0.mca": os.urandom(4096),
        "plugins/Foo/config.yml": b"a: 1\n",
    }
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.fixture
def server(fake_server):
    populate(fake_server.path)
    return fake_server


@pytest.fixture
def manager(tmp_path, catalog, server):
    manager = ServerManager(tmp_path / "servers", catalog=catalog)
    manager._servers[server.id] = server
    manager.save()
    return manager


@pytest.fixture
def fake_jar_download(monkeypatch):
    """Download writes ``new jar:<url>`` (through the real ``.part`` + rename)."""
    calls: list[str] = []

    def fake_download(url, destination, **_):
        calls.append(url)
        destination = Path(destination)
        part = destination.with_name(destination.name + ".part")
        part.write_bytes(f"new jar:{url}".encode())
        os.replace(part, destination)
        return destination

    monkeypatch.setattr("mcsc.servers.base.download_file", fake_download)
    monkeypatch.setattr("mcsc.servers.forge.download_file", fake_download)
    return calls


def failing_download(monkeypatch, error=DownloadError("network down")):
    def boom(url, destination, **_):
        Path(destination).with_name(Path(destination).name + ".part").write_bytes(b"half")
        raise error

    monkeypatch.setattr("mcsc.servers.base.download_file", boom)
    monkeypatch.setattr("mcsc.servers.forge.download_file", boom)


def registry_version(manager, server) -> str:
    data = json.loads(manager.registry_file.read_text(encoding="utf-8"))
    return data[server.id]["version"]


# ------------------------------------------------------- vanilla / paper


def test_upgrade_swaps_jar_and_keeps_files(manager, server, fake_jar_download):
    before = hashes(server.path)

    backup = manager.change_version(server, "1.21.5")

    assert fake_jar_download == ["https://example.invalid/vanilla-1.21.5.jar"]
    assert server.version == "1.21.5"
    assert registry_version(manager, server) == "1.21.5"
    assert server.jar_path.read_bytes() == b"new jar:https://example.invalid/vanilla-1.21.5.jar"
    after = hashes(server.path)
    assert after.pop("server.jar") != before.pop("server.jar")
    assert after == before  # world, properties, eula, ops, whitelist, plugins untouched
    assert not (server.path / VERSION_CHANGE_MARKER).exists()
    assert not server._old_jar_path.exists() and not server._new_jar_path.exists()

    assert backup is not None and backup.kind is BackupKind.BEFORE_UPGRADE
    assert backup.version == "1.21.4"
    assert manager.list_backups(server) == [backup]
    assert server.operation is None


def test_upgrade_without_backup(manager, server, fake_jar_download):
    assert manager.change_version(server, "1.21.5", backup=False) is None
    assert manager.list_backups(server) == []
    assert server.version == "1.21.5"


def test_downgrade_allowed(manager, server, fake_jar_download):
    manager.change_version(server, "1.20.4")
    assert server.version == "1.20.4"


def test_failed_download_leaves_server_identical(manager, server, monkeypatch):
    before = hashes(server.path)
    failing_download(monkeypatch)

    with pytest.raises(DownloadError):
        manager.change_version(server, "1.21.5")

    assert server.version == "1.21.4"
    assert registry_version(manager, server) == "1.21.4"
    assert hashes(server.path) == before
    assert server.operation is None


def test_failed_save_rolls_back_jar(manager, server, fake_jar_download, monkeypatch):
    before = hashes(server.path)

    def broken_save():
        raise OSError("disk full")

    monkeypatch.setattr(manager, "save", broken_save)
    with pytest.raises(OSError, match="disk full"):
        manager.change_version(server, "1.21.5", backup=False)

    assert server.version == "1.21.4"
    assert hashes(server.path) == before


def test_failed_backup_changes_nothing(manager, server, fake_jar_download, monkeypatch):
    before = hashes(server.path)

    def broken_backup(*args, **kwargs):
        raise BackupError("no space")

    monkeypatch.setattr(manager, "_write_backup", broken_backup)
    with pytest.raises(BackupError):
        manager.change_version(server, "1.21.5")

    assert fake_jar_download == []
    assert server.version == "1.21.4"
    assert hashes(server.path) == before


def test_not_enough_disk_space(manager, server, fake_jar_download, monkeypatch):
    usage = type("Usage", (), {"free": 10})
    monkeypatch.setattr("mcsc.backup.shutil.disk_usage", lambda _: usage)
    with pytest.raises(InsufficientDiskSpaceError):
        manager.change_version(server, "1.21.5")
    assert fake_jar_download == []
    assert manager.list_backups(server) == []


def test_invalid_targets(manager, server, fake_jar_download):
    with pytest.raises(VersionNotFoundError):
        manager.change_version(server, "9.9.9")
    with pytest.raises(ValueError):
        manager.change_version(server, "1.21.4")
    with pytest.raises(ValueError):
        manager.change_version(server, "")
    assert fake_jar_download == []
    assert manager.list_backups(server) == []


async def test_refused_while_running(manager, server, fake_jar_download):
    await server.start()
    try:
        with pytest.raises(ServerRunningError):
            manager.change_version(server, "1.21.5")
        with pytest.raises(ServerRunningError):
            server.change_version("https://example.invalid/x.jar", "1.21.5")
    finally:
        await server.kill()
    assert server.version == "1.21.4"


async def test_async_holds_busy_lock(manager, server, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_download(url, destination, **_):
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
        Path(destination).write_bytes(b"new")
        return Path(destination)

    monkeypatch.setattr("mcsc.servers.base.download_file", slow_download)
    task = asyncio.create_task(manager.change_version_async(server, "1.21.5", backup=False))
    await started.wait()

    assert server.operation == "change version"
    assert server in manager.busy_servers
    with pytest.raises(ServerBusyError):
        await server.start()
    with pytest.raises(ServerBusyError):
        manager.backup(server)

    release.set()
    await task
    assert server.version == "1.21.5"
    assert server.operation is None


def test_server_level_change_version(server, fake_jar_download):
    server.change_version("https://example.invalid/v.jar", "1.21.5")
    assert server.version == "1.21.5"
    assert server.jar_path.read_bytes() == b"new jar:https://example.invalid/v.jar"
    assert not server._old_jar_path.exists()


# ----------------------------------------------------------- recovery


def write_marker(server, to_version="1.21.5", backup=None):
    (server.path / VERSION_CHANGE_MARKER).write_text(
        json.dumps({"from_version": server.version, "to_version": to_version, "backup": backup}),
        encoding="utf-8",
    )


@pytest.mark.parametrize("stage", ["downloading", "jar_moved", "jar_swapped"])
def test_recovery_rolls_back_interrupted_change(manager, server, stage):
    before = hashes(server.path)
    write_marker(server)
    jar, new, old = server.jar_path, server._new_jar_path, server._old_jar_path
    if stage == "downloading":
        new.with_name(new.name + ".part").write_bytes(b"half")
    elif stage == "jar_moved":
        new.write_bytes(b"new")
        os.replace(jar, old)
    else:
        os.replace(jar, old)
        jar.write_bytes(b"new")

    manager.cleanup_temporary_files()

    assert server.version == "1.21.4"
    assert hashes(server.path) == before


def test_recovery_completes_saved_change(manager, server):
    write_marker(server)
    os.replace(server.jar_path, server._old_jar_path)
    server.jar_path.write_bytes(b"new")
    server.config.version = "1.21.5"  # registry already saved with the new version
    manager.save()

    manager.cleanup_temporary_files()

    assert server.version == "1.21.5"
    assert server.jar_path.read_bytes() == b"new"
    assert not server._old_jar_path.exists()
    assert not (server.path / VERSION_CHANGE_MARKER).exists()


# --------------------------------------------------------------- forge


@pytest.fixture
def forge(manager, tmp_path):
    config = ServerConfig(
        name="Forge", version=FORGE_OLD, server_type=ServerType.FORGE, path=tmp_path / "forge"
    )
    server = ForgeServer(config)
    lib = server.server_dir / "libraries/net/minecraftforge/forge" / FORGE_OLD
    lib.mkdir(parents=True)
    for name in ("win_args.txt", "unix_args.txt"):
        (lib / name).write_text("old args")
    (server.server_dir / "user_jvm_args.txt").write_text("-XX:+MyFlag\n")
    (server.server_dir / "mods").mkdir()
    (server.server_dir / "mods/mod.jar").write_bytes(b"mod")
    (server.server_dir / "world").mkdir()
    (server.server_dir / "world/level.dat").write_bytes(os.urandom(128))
    server.accept_eula()
    manager._servers[server.id] = server
    manager.save()
    return server


def fake_installer(monkeypatch, *, fail=False, installs=FORGE_NEW):
    """Simulate the Forge installer: writes the new args files and resets user_jvm_args.txt."""

    def run(self):
        (self.server_dir / "user_jvm_args.txt").write_text("# installer defaults\n")
        (self.server_dir / "run.bat").write_text("installer")
        if fail:
            raise InstallError("installer exited with code 1")
        lib = self.server_dir / "libraries/net/minecraftforge/forge" / installs
        lib.mkdir(parents=True, exist_ok=True)
        for name in ("win_args.txt", "unix_args.txt"):
            (lib / name).write_text("new args")

    monkeypatch.setattr(ForgeServer, "_run_installer", run)


def test_forge_upgrade_keeps_user_jvm_args(manager, forge, fake_jar_download, monkeypatch):
    fake_installer(monkeypatch)

    backup = manager.change_version(forge, FORGE_NEW)

    assert forge.version == FORGE_NEW
    assert registry_version(manager, forge) == FORGE_NEW
    assert fake_jar_download == ["https://example.invalid/forge-new.jar"]
    assert (forge.server_dir / "user_jvm_args.txt").read_text() == "-XX:+MyFlag\n"
    assert not forge._saved_jvm_args_path.exists()
    assert f"forge/{FORGE_NEW}/" in forge.build_command()[-2]
    assert (forge.server_dir / "mods/mod.jar").read_bytes() == b"mod"
    assert backup is not None and backup.kind is BackupKind.BEFORE_UPGRADE


def test_forge_failed_install_restores_backup(manager, forge, fake_jar_download, monkeypatch):
    before = hashes(forge.path)
    fake_installer(monkeypatch, fail=True)

    with pytest.raises(InstallError):
        manager.change_version(forge, FORGE_NEW)

    assert forge.version == FORGE_OLD
    assert registry_version(manager, forge) == FORGE_OLD
    assert hashes(forge.path) == before  # installer leftovers gone too
    # Only the before_upgrade backup: the rollback doesn't add a before_restore one.
    assert [b.kind for b in manager.list_backups(forge)] == [BackupKind.BEFORE_UPGRADE]


def test_forge_wrong_version_installed_fails(manager, forge, fake_jar_download, monkeypatch):
    fake_installer(monkeypatch, installs="1.20.1-47.9.9")
    with pytest.raises(InstallError):
        manager.change_version(forge, FORGE_NEW, backup=False)
    assert forge.version == FORGE_OLD
    assert (forge.server_dir / "user_jvm_args.txt").read_text() == "-XX:+MyFlag\n"


def test_forge_failure_without_backup_keeps_jvm_args(
    manager, forge, fake_jar_download, monkeypatch
):
    fake_installer(monkeypatch, fail=True)
    with pytest.raises(InstallError):
        manager.change_version(forge, FORGE_NEW, backup=False)
    assert forge.version == FORGE_OLD
    assert (forge.server_dir / "user_jvm_args.txt").read_text() == "-XX:+MyFlag\n"
    assert not forge._saved_jvm_args_path.exists()


def test_forge_recovery_restores_backup(manager, forge, fake_jar_download, monkeypatch):
    before = hashes(forge.path)
    backup = manager.backup(forge, BackupKind.BEFORE_UPGRADE)
    write_marker(forge, FORGE_NEW, str(backup.path))
    fake_installer(monkeypatch)
    forge._run_installer()  # the installer ran, then the app died

    manager.cleanup_temporary_files()

    assert forge.version == FORGE_OLD
    assert hashes(forge.path) == before
