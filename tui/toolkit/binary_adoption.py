"""Explicitly adopt official legacy RTK, kubectl and Minikube release binaries."""
from __future__ import annotations

import hashlib
import tarfile
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

KEYS = frozenset(("kubectl", "minikube", "rtk"))
VERSION = re.compile(r"\d+\.\d+\.\d+")
SHA256 = re.compile(r"[0-9a-f]{64}")


def eligible(key, path):
    if key == "rtk":
        try:
            binary = Path(path or "")
            return (binary == Path.home() / ".local/bin/rtk" and binary.is_file()
                    and not binary.is_symlink() and binary.stat().st_uid == os.getuid()
                    and os.access(binary.parent, os.W_OK))
        except OSError:
            return False
    if key not in KEYS or path != "/usr/local/bin/" + key:
        return False
    try:
        info = Path(path).lstat()
        return stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
    except OSError:
        return False


def output(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=15).strip()


def digest(path):
    with path.open("rb") as stream:
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
        return h.hexdigest()


def rtk_release_digest(path, version, arch):
    targets = ("x86_64-unknown-linux-musl", "x86_64-unknown-linux-gnu") if arch == "amd64" else ("aarch64-unknown-linux-gnu", "aarch64-unknown-linux-musl")
    base = "https://github.com/rtk-ai/rtk/releases/download/v" + version + "/"
    checksums = output("curl", "-fsSL", "--max-time", "15", base + "checksums.txt")
    expected = {}
    for line in checksums.splitlines():
        fields = line.split()
        if len(fields) == 2 and SHA256.fullmatch(fields[0]):
            expected[fields[1].lstrip("*")] = fields[0]
    for target in targets:
        for prefix in ("rtk", "rtk-oss"):
            asset = prefix + "-" + target + ".tar.gz"
            if asset not in expected:
                continue
            with tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "release.tar.gz"
                subprocess.run(["curl", "-fsSL", "--max-time", "90", "-o", str(archive), base + asset], check=True, timeout=100)
                if digest(archive) != expected[asset]:
                    raise ValueError("Official RTK archive checksum mismatch.")
                with tarfile.open(archive, "r:gz") as tar:
                    members = [m for m in tar.getmembers() if m.isfile() and Path(m.name).name in ("rtk", "rtk-oss")]
                    if len(members) != 1:
                        continue
                    stream = tar.extractfile(members[0])
                    if stream is None:
                        continue
                    with stream:
                        actual = hashlib.sha256()
                        for block in iter(lambda: stream.read(1024 * 1024), b""):
                            actual.update(block)
                    if digest(path) == actual.hexdigest():
                        return actual.hexdigest()
    raise ValueError("RTK does not match a published release; binary preserved. Reinstall using official instructions.")


def adopt(key, version):
    if key not in KEYS or not VERSION.fullmatch(version):
        raise ValueError("Unsupported binary or release version.")
    active = shutil.which(key)
    if not eligible(key, active):
        raise ValueError("Only eligible regular binaries at verified installation paths may be adopted.")
    path = Path(active)
    from .resources import binary_version
    if binary_version(key, active) != version:
        raise ValueError("Installed version changed; review again.")
    # Never take over an APT package or a symlink, even with a matching digest.
    for query in (active, str(path.resolve())):
        result = subprocess.run(["dpkg-query", "-S", query], capture_output=True, timeout=5, check=False)
        if result.returncode != 1:
            raise ValueError("Package ownership present or cannot be checked.")
    arch = output("dpkg", "--print-architecture")
    if arch not in ("amd64", "arm64"):
        raise ValueError("Unsupported architecture.")
    url = ("https://dl.k8s.io/release/v" + version + "/bin/linux/" + arch + "/kubectl.sha256"
           if key == "kubectl" else
           "https://github.com/kubernetes/minikube/releases/download/v" + version + "/minikube-linux-" + arch + ".sha256")
    expected = rtk_release_digest(path, version, arch) if key == "rtk" else output("curl", "-fsSL", "--max-time", "10", url)
    if not SHA256.fullmatch(expected) or digest(path) != expected:
        raise ValueError("Official release checksum mismatch; binary preserved.")
    state = Path.home() / ".local/state/devbox-bootstrap/managed"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = state / (key + ".sha256")
    if state.is_symlink() or receipt.is_symlink() or (receipt.exists() and not receipt.is_file()):
        raise ValueError("Unsafe ownership receipt path.")
    # Revalidate exact target and content immediately before atomic receipt write.
    if shutil.which(key) != active or not eligible(key, active) or digest(path) != expected:
        raise ValueError("Binary changed during adoption.")
    with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(expected + "\n")
    try:
        os.replace(temporary, receipt)
    finally:
        temporary.unlink(missing_ok=True)
    print(key + " adopted; binary unchanged. Refresh inventory to enable safe updates.")


def main():
    if len(sys.argv) != 3 or os.geteuid() == 0:
        return 2
    try:
        adopt(sys.argv[1], sys.argv[2])
    except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print("Adoption refused: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
