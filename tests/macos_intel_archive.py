"""Verify the executable architecture inside the signed macOS Intel archive."""
import struct
import sys
import tarfile


with tarfile.open(sys.argv[1], "r:gz") as archive:
    expected = (
        "/Contents/MacOS/home-library",
        "/Contents/Resources/engine/hl-engine",
        "/Contents/Resources/engine/hl-python/hl-python",
    )
    members = archive.getmembers()
    for suffix in expected:
        matches = [item for item in members if item.name.endswith(suffix) and item.isfile()]
        if len(matches) != 1:
            raise SystemExit(f"Expected one executable: {suffix}")
        with archive.extractfile(matches[0]) as executable:
            magic, cpu = struct.unpack("<II", executable.read(8))
        if (magic, cpu) != (0xFEEDFACF, 0x01000007):
            raise SystemExit(f"File is not a Mach-O x86_64 executable: {suffix}")
        print(f"PASS: Intel Mach-O {suffix}")
