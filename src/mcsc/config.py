"""Server configuration model."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4


class ServerType(IntEnum):
    """Supported server distributions.

    Values match the legacy ``jar_type`` integers used by minecraft-server-creator.
    """

    VANILLA = 0
    PAPER = 1
    FORGE = 2
    FABRIC = 3

    @property
    def label(self) -> str:
        """Display name of the server type."""
        return self.name.capitalize()


class ServerState(StrEnum):
    """Lifecycle state of a server process."""

    STOPPED = "stopped"
    INSTALLING = "installing"
    """Downloading Java and/or installing the server files before the first start."""
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"


JAVA_AUTO = "auto"
"""``ServerConfig.java_path`` value: use a Java runtime downloaded and managed by mcsc."""

# Legacy keys (minecraft-server-creator servers.json) -> ServerConfig fields
_LEGACY_KEYS = {
    "jar_type": "server_type",
    "dedicated_ram": "ram_gb",
    "folder_path": "path",
    "uuid": "id",
}


@dataclass
class ServerConfig:
    """Persistent settings of a single server.

    ``path`` is the server's root folder. It is assigned by
    :class:`mcsc.ServerManager` when the server is created.

    ``java_path`` is :data:`JAVA_AUTO` (a runtime managed by
    :class:`mcsc.JavaManager`, matching the Minecraft version), ``"java"``
    (the one on ``PATH``) or the path of a ``java`` executable.
    ``installed`` is ``False`` until the server files have been downloaded
    (it happens on the first :meth:`~mcsc.MinecraftServer.start`).
    ``port`` and ``address`` are the initial values of ``server-port`` and
    ``server-ip``, written to ``server.properties`` on start if missing there.
    From then on that file is the source of truth: read the current values
    from :attr:`mcsc.MinecraftServer.port` and :attr:`mcsc.MinecraftServer.address`.
    """

    name: str
    version: str
    server_type: ServerType = ServerType.VANILLA
    ram_gb: int = 2
    port: int = 25565
    address: str | None = None
    java_path: str = JAVA_AUTO
    jvm_args: list[str] = field(default_factory=list)
    id: str = field(default_factory=lambda: str(uuid4()))
    path: Path | None = None
    installed: bool = True

    def __post_init__(self) -> None:
        self.server_type = ServerType(self.server_type)
        self.ram_gb = int(self.ram_gb)
        self.port = int(self.port)
        if self.path is not None:
            self.path = Path(self.path)
        if self.address in ("", "default"):
            self.address = None
        if not self.java_path:
            self.java_path = JAVA_AUTO
        self.installed = bool(self.installed)

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable representation."""
        data = asdict(self)
        data["server_type"] = int(self.server_type)
        data["path"] = str(self.path) if self.path is not None else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServerConfig:
        """Build a config from :meth:`to_dict` output or a legacy servers.json entry.

        Unknown keys are ignored.
        """
        normalized: dict[str, Any] = {}
        for key, value in data.items():
            normalized.setdefault(_LEGACY_KEYS.get(key, key), value)
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in normalized.items() if k in known})
