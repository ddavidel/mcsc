import asyncio
import gc
import logging
import subprocess
import sys
import weakref

import pytest

from mcsc import (
    EulaNotAcceptedError,
    ForgeServer,
    ServerConfig,
    ServerNotRunningError,
    ServerRunningError,
    ServerState,
    ServerType,
    UnsupportedVersionError,
)


async def wait_for_state(server, state, timeout=10):
    async def _poll():
        while server.state is not state:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(_poll(), timeout)


async def test_start_stop_lifecycle(fake_server):
    states, lines = [], []
    fake_server.add_state_listener(lambda srv, old, new: states.append(new))
    fake_server.add_output_listener(lambda srv, line: lines.append(line))

    await fake_server.start()
    assert fake_server.pid is not None
    await wait_for_state(fake_server, ServerState.RUNNING)

    with pytest.raises(ServerRunningError):
        await fake_server.start()

    await fake_server.send_command("say hi")
    returncode = await fake_server.stop(timeout=10)

    assert returncode == 0
    assert fake_server.state is ServerState.STOPPED
    assert fake_server.pid is None
    assert states == [
        ServerState.STARTING,
        ServerState.RUNNING,
        ServerState.STOPPING,
        ServerState.STOPPED,
    ]
    assert "> say hi" in lines
    assert list(fake_server.output) == lines


async def test_async_listener_is_scheduled(fake_server):
    seen = asyncio.Event()

    async def listener(srv, line):
        seen.set()

    fake_server.add_output_listener(listener)
    await fake_server.start()
    await asyncio.wait_for(seen.wait(), 10)
    await fake_server.stop(timeout=10)


async def test_async_listener_survives_garbage_collection(fake_server):
    done = []

    async def listener(srv, line):
        # Nothing else references this future: only the server keeps the task alive
        future = asyncio.get_running_loop().create_future()
        ref = weakref.ref(future)
        asyncio.get_running_loop().call_later(0.05, lambda: (f := ref()) and f.set_result(None))
        await future
        done.append(line)

    fake_server._notify([listener], "x")
    await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0.2)
    assert done == ["x"]
    assert not fake_server._listener_tasks


async def test_async_listener_error_is_logged(fake_server, caplog):
    async def listener(srv, line):
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR, logger="mcsc"):
        fake_server._notify([listener], "x")
        await asyncio.sleep(0.05)
    [record] = [r for r in caplog.records if r.name.startswith("mcsc")]
    assert "boom" in str(record.exc_info[1])


@pytest.mark.parametrize("command", ["say hi\nstop", "say hi\r\nstop", "say hi\rstop"])
async def test_send_command_refuses_multiple_lines(fake_server, command):
    await fake_server.start()
    await wait_for_state(fake_server, ServerState.RUNNING)
    with pytest.raises(ValueError):
        await fake_server.send_command(command)
    assert fake_server.state is ServerState.RUNNING
    await fake_server.send_command("say ok\n")
    await fake_server.stop(timeout=10)
    assert "> say ok" in fake_server.output
    assert "> say hi" not in fake_server.output


async def test_stop_kills_hung_server(fake_server):
    fake_server.extra_args = ["--ignore-stop"]
    await fake_server.start()
    await wait_for_state(fake_server, ServerState.RUNNING)
    await fake_server.stop(timeout=0.5)
    assert fake_server.state is ServerState.STOPPED
    assert fake_server.returncode not in (0, None)


async def test_stop_when_not_running(fake_server):
    with pytest.raises(ServerNotRunningError):
        await fake_server.stop()
    with pytest.raises(ServerNotRunningError):
        await fake_server.send_command("list")


async def test_start_requires_eula(fake_server):
    fake_server.eula_path.unlink()
    with pytest.raises(EulaNotAcceptedError):
        await fake_server.start()
    assert fake_server.state is ServerState.STOPPED


def test_properties_roundtrip(fake_server):
    path = fake_server.server_dir / "server.properties"
    path.write_text("#Minecraft server properties\n#date\nmotd=Hello\nmax-players=20\n")
    props = fake_server.read_properties()
    assert props == {"motd": "Hello", "max-players": "20"}

    props["motd"] = "Changed"
    fake_server.write_properties(props)
    text = path.read_text()
    assert text.startswith("#Minecraft server properties\n#date\n")
    assert "motd=Changed" in text
    assert fake_server.available_config_files() == ["server.properties"]


def test_network_settings_fall_back_to_config(fake_server):
    fake_server.config.port = 25570
    assert (fake_server.port, fake_server.address) == (25570, None)
    assert fake_server.socket_address == "0.0.0.0:25570"

    fake_server.config.address = "10.0.0.1"
    fake_server.write_properties({"motd": "Hello"})
    assert fake_server.socket_address == "10.0.0.1:25570"


def test_network_settings_come_from_server_properties(fake_server):
    fake_server.config.address = "10.0.0.1"
    fake_server.write_properties({"server-port": 25580, "server-ip": "127.0.0.1"})
    assert fake_server.port == 25580
    assert fake_server.address == "127.0.0.1"
    assert fake_server.socket_address == "127.0.0.1:25580"

    fake_server.write_properties({"server-port": 25580, "server-ip": ""})
    assert fake_server.address is None
    assert fake_server.socket_address == "0.0.0.0:25580"

    with pytest.raises(AttributeError):
        fake_server.port = 1
    with pytest.raises(AttributeError):
        fake_server.address = "x"


@pytest.mark.parametrize("value", ["", "abc", "0", "-1", "65536", "25565.0"])
def test_invalid_port_falls_back_to_config(fake_server, value):
    fake_server.config.port = 25570
    fake_server.write_properties({"server-port": value})
    assert fake_server.port == 25570


def test_network_settings_with_java_escapes_and_bad_encoding(fake_server):
    path = fake_server.server_dir / "server.properties"
    path.write_bytes(b"motd=caff\xe8\nserver-ip=\\:\\:1\nserver-port=25580\n")
    assert fake_server.port == 25580
    assert fake_server.address == "::1"


async def test_first_start_writes_port_and_address(fake_server):
    fake_server.config.port = 25570
    fake_server.config.address = "127.0.0.1"
    await fake_server.start()
    await fake_server.stop(timeout=10)
    assert fake_server.read_properties() == {"server-port": "25570", "server-ip": "127.0.0.1"}


async def test_start_adds_only_the_missing_keys(fake_server):
    path = fake_server.server_dir / "server.properties"
    original = b"#header\r\nmotd=caff\xe8\r\n\r\n# inner comment\r\nserver-ip="
    path.write_bytes(original)
    fake_server.config.port = 25570
    fake_server.config.address = "127.0.0.1"
    for _ in range(2):  # the second start has nothing to add
        await fake_server.start()
        await fake_server.stop(timeout=10)
        assert path.read_bytes() == original + b"\r\nserver-port=25570\r\n"
    assert fake_server.address is None


async def test_start_never_overwrites_the_port(fake_server):
    path = fake_server.server_dir / "server.properties"
    path.write_bytes(b"server-port=25580\n")
    fake_server.config.port = 25570
    await fake_server.start()
    await fake_server.stop(timeout=10)
    assert path.read_bytes() == b"server-port=25580\n"
    assert fake_server.port == 25580


def test_config_path_cannot_escape(fake_server):
    with pytest.raises(ValueError):
        fake_server.config_file_path("../outside.txt")


def make_forge(tmp_path, version="1.20.6-50.1.39"):
    config = ServerConfig(
        name="Forge", version=version, server_type=ServerType.FORGE, ram_gb=6, path=tmp_path / "f"
    )
    return ForgeServer(config)


def test_forge_command_uses_args_file(tmp_path):
    server = make_forge(tmp_path)
    lib = server.server_dir / "libraries/net/minecraftforge/forge/1.20.6-50.1.39"
    lib.mkdir(parents=True)
    (lib / "win_args.txt").touch()
    (lib / "unix_args.txt").touch()
    (server.server_dir / "user_jvm_args.txt").touch()

    command = server.build_command()
    assert command[:4] == ["java", "@user_jvm_args.txt", "-Xmx6G", "-Xms6G"]
    assert command[-2].startswith("@libraries/net/minecraftforge/forge/1.20.6-50.1.39/")
    assert command[-1] == "nogui"


def test_forge_unsupported_layout(tmp_path):
    server = make_forge(tmp_path, "1.12.2-14.23.5.2860")
    server.server_dir.mkdir(parents=True)
    with pytest.raises(UnsupportedVersionError):
        server.build_command()


async def test_java_runs_without_console_window(fake_server, monkeypatch):
    from mcsc.servers import base
    from mcsc.system import NO_WINDOW_FLAGS

    seen = {}
    original = base.asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        seen.update(kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(base.asyncio, "create_subprocess_exec", spy)
    await fake_server.start()
    await wait_for_state(fake_server, ServerState.RUNNING)
    await fake_server.stop(timeout=10)

    assert seen["creationflags"] == NO_WINDOW_FLAGS
    if sys.platform == "win32":
        assert NO_WINDOW_FLAGS == subprocess.CREATE_NO_WINDOW
    else:
        assert NO_WINDOW_FLAGS == 0
