"""Stand-in for a Minecraft server process, used by the tests.

Prints a startup log, echoes commands, exits on "stop".
Pass "--ignore-stop" to simulate a hung server, "--class-version-error" to
die at startup like a server run with a too old Java (needs Java 21).
"""

import sys

ignore_stop = "--ignore-stop" in sys.argv

if "--class-version-error" in sys.argv:
    print(
        "Error: LinkageError occurred while loading main class net.minecraft.bundler.Main",
        flush=True,
    )
    print(
        "\tjava.lang.UnsupportedClassVersionError: net/minecraft/bundler/Main has been compiled "
        "by a more recent version of the Java Runtime (class file version 65.0), this version "
        "of the Java Runtime only recognizes class file versions up to 61.0",
        flush=True,
    )
    sys.exit(1)

print("Starting minecraft server version 1.21.4", flush=True)
print('[Server thread/INFO]: Done (1.234s)! For help, type "help"', flush=True)

for line in sys.stdin:
    command = line.strip()
    print(f"> {command}", flush=True)
    if command == "stop" and not ignore_stop:
        print("Stopping the server", flush=True)
        sys.exit(0)
