"""mcsc - create, run and manage Minecraft servers.

Quick start::

    import asyncio
    from mcsc import ServerManager, ServerType

    manager = ServerManager("servers")
    manager.load()
    # Instant: files and Java are downloaded on the first start.
    server = manager.create("My server", "1.21.4", ServerType.PAPER, accept_eula=True)

    async def main():
        server.add_output_listener(lambda srv, line: print(line))
        await server.start()      # installs (INSTALLING), then starts
        ...
        await server.stop()

    asyncio.run(main())
"""

import logging

from mcsc.addons import Addon, AddonKind, read_metadata
from mcsc.backup import (
    DEFAULT_EXCLUDE,
    FORMAT_VERSION,
    Backup,
    BackupKind,
    BackupManifest,
    create_archive,
    extract_archive,
    read_manifest,
)
from mcsc.config import JAVA_AUTO, ServerConfig, ServerState, ServerType
from mcsc.events import (
    JavaExitDiagnosis,
    JavaInstallFinished,
    JavaSwitchedToAuto,
    JavaSwitchReason,
    ServerEvent,
    ServerInstalled,
)
from mcsc.exceptions import (
    AddonError,
    AddonExistsError,
    AddonNotFoundError,
    AddonsNotSupportedError,
    BackupError,
    DownloadError,
    EulaNotAcceptedError,
    IncompatibleBackupError,
    IncompatibleJavaError,
    InstallCancelledError,
    InstallError,
    InsufficientDiskSpaceError,
    InvalidAddonError,
    InvalidArchiveError,
    InvalidServerFolderError,
    JavaNotFoundError,
    JavaNotInstalledError,
    MCSCError,
    ServerBusyError,
    ServerNotFoundError,
    ServerNotInstalledError,
    ServerNotRunningError,
    ServerRunningError,
    ServerStateError,
    UnsupportedArchiveVersionError,
    UnsupportedPlatformError,
    UnsupportedVersionError,
    VersionNotFoundError,
)
from mcsc.folders import DetectedServer, detect_server_folder
from mcsc.java import (
    JavaManager,
    JavaRequirement,
    JavaRequirements,
    JavaRuntime,
    diagnose_java_error,
    probe_java,
    required_java,
)
from mcsc.manager import ArchiveInfo, ServerManager
from mcsc.monitor import ProcessMonitor, ResourceUsage
from mcsc.servers import (
    LOG_PREFIX,
    FabricServer,
    ForgeServer,
    MinecraftServer,
    PaperServer,
    VanillaServer,
    server_from_config,
)
from mcsc.system import suggested_ram_gb, total_ram_gb
from mcsc.versions import VersionCatalog

logging.getLogger(__name__).addHandler(logging.NullHandler())

__version__ = "0.5.0"

__all__ = [
    "DEFAULT_EXCLUDE",
    "FORMAT_VERSION",
    "JAVA_AUTO",
    "LOG_PREFIX",
    "Addon",
    "AddonError",
    "AddonExistsError",
    "AddonKind",
    "AddonNotFoundError",
    "AddonsNotSupportedError",
    "ArchiveInfo",
    "Backup",
    "BackupError",
    "BackupKind",
    "BackupManifest",
    "DetectedServer",
    "DownloadError",
    "EulaNotAcceptedError",
    "FabricServer",
    "ForgeServer",
    "IncompatibleBackupError",
    "IncompatibleJavaError",
    "InstallCancelledError",
    "InstallError",
    "InsufficientDiskSpaceError",
    "InvalidAddonError",
    "InvalidArchiveError",
    "InvalidServerFolderError",
    "JavaExitDiagnosis",
    "JavaInstallFinished",
    "JavaManager",
    "JavaNotFoundError",
    "JavaNotInstalledError",
    "JavaRequirement",
    "JavaRequirements",
    "JavaRuntime",
    "JavaSwitchReason",
    "JavaSwitchedToAuto",
    "MCSCError",
    "MinecraftServer",
    "PaperServer",
    "ProcessMonitor",
    "ResourceUsage",
    "ServerBusyError",
    "ServerConfig",
    "ServerEvent",
    "ServerInstalled",
    "ServerManager",
    "ServerNotFoundError",
    "ServerNotInstalledError",
    "ServerNotRunningError",
    "ServerRunningError",
    "ServerState",
    "ServerStateError",
    "ServerType",
    "UnsupportedArchiveVersionError",
    "UnsupportedPlatformError",
    "UnsupportedVersionError",
    "VanillaServer",
    "VersionCatalog",
    "VersionNotFoundError",
    "create_archive",
    "detect_server_folder",
    "diagnose_java_error",
    "extract_archive",
    "probe_java",
    "read_manifest",
    "read_metadata",
    "required_java",
    "server_from_config",
    "suggested_ram_gb",
    "total_ram_gb",
]
