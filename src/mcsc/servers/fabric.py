"""Fabric server."""

from pathlib import Path

from mcsc.addons import AddonKind
from mcsc.config import ServerType
from mcsc.servers.base import MinecraftServer


class FabricServer(MinecraftServer):
    """Fabric server (mods via Fabric Loader).

    The downloaded jar is the Fabric server launcher: it runs like a Vanilla
    jar and, on first start, downloads the Minecraft server and the loader
    libraries into :attr:`server_dir`.
    """

    server_type = ServerType.FABRIC
    addon_kind = AddonKind.MOD

    @property
    def mods_dir(self) -> Path:
        return self.server_dir / "mods"

    @property
    def addons_dir(self) -> Path:
        return self.mods_dir
