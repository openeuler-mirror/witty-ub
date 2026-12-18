"""Stream the stopped container's old upload directory into the persistent volume."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
from tempfile import NamedTemporaryFile

UPLOAD_ROOT = Path("/var/witty-ub/latency/file/file_upload")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def migrate(stream, root):
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for item in archive:
            path = PurePosixPath(item.name)
            if path == PurePosixPath("file_upload") and (
                item.isdir() or (item.issym() and item.linkname == str(UPLOAD_ROOT))
            ):
                continue
            if not item.isfile() or path.parent != PurePosixPath("file_upload") or path.name == "..":
                raise ValueError(f"Unexpected legacy upload entry: {item.name}")
            dest = root / path.name
            with archive.extractfile(item) as src, NamedTemporaryFile(dir=root) as tmp:
                shutil.copyfileobj(src, tmp, 1024 * 1024)
                tmp.flush()
                os.fsync(tmp.fileno())
                try:
                    # Publish complete files atomically, without replacing existing data.
                    os.link(tmp.name, dest)
                except FileExistsError:
                    if dest.is_symlink() or not dest.is_file() or digest(dest) != digest(Path(tmp.name)):
                        raise ValueError(f"Conflicting upload already exists: {dest}")


if __name__ == "__main__":
    migrate(sys.stdin.buffer, UPLOAD_ROOT)
