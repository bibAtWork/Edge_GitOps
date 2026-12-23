#!/usr/bin/env python3
"""Cutover step 4: copy Longhorn and SeaweedFS to the new volume, extent for extent.

    copy.py selftest DIR              show the check catches what cp gets wrong
    copy.py copy SRC DST              SRC holds longhorn0/ and seaweedfs/, DST is the empty volume

A Longhorn replica is a stack of sparse files: where the upper file has no extent, the engine
reads the one below. "Has an extent" is what FIEMAP reports, preallocated blocks included, so a
copy can be byte for byte identical and still hand out stale data. `cp` and `rsync` in any
sparse mode get this wrong: they drop written zeros, or leave preallocated blocks in the holes.
Comparing bytes, or holes as SEEK_HOLE reports them, does not show it.
"""
import fcntl
import hashlib
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile

FS_IOC_FIEMAP = 0xC020660B
FIEMAP_FLAG_SYNC, LAST = 1, 0x1
HEADER = struct.Struct("=QQIIII")
EXTENT = struct.Struct("=QQQQQIIII")


def ranges(path):
    """Allocated ranges within the file, merged."""
    size, out, start = os.path.getsize(path), [], 0
    fd = os.open(path, os.O_RDONLY)
    try:
        while True:
            buffer = bytearray(HEADER.size + 512 * EXTENT.size)
            HEADER.pack_into(buffer, 0, start, (1 << 64) - 1 - start, FIEMAP_FLAG_SYNC, 0, 512, 0)
            fcntl.ioctl(fd, FS_IOC_FIEMAP, buffer)
            mapped = HEADER.unpack_from(buffer, 0)[3]
            if not mapped:
                return out
            for index in range(mapped):
                fields = EXTENT.unpack_from(buffer, HEADER.size + index * EXTENT.size)
                logical, length, flags = fields[0], fields[2], fields[5]
                if logical < size:
                    end = min(logical + length, size)
                    if out and out[-1][1] >= logical:
                        out[-1][1] = max(out[-1][1], end)
                    else:
                        out.append([logical, end])
                if flags & LAST:
                    return out
            start = logical + length
    finally:
        os.close(fd)


def digest(path):
    value = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            value.update(block)
    return value.hexdigest()


def copy_file(source, target):
    with open(source, "rb") as src, open(target, "xb") as dst:
        # Full size first: a write that extends a file makes XFS preallocate into the holes.
        os.ftruncate(dst.fileno(), os.fstat(src.fileno()).st_size)
        for start, end in ranges(source):
            while start < end:
                data = os.pread(src.fileno(), min(1 << 22, end - start), start)
                if not data:
                    raise OSError(f"short read: {source}")
                os.pwrite(dst.fileno(), data, start)
                start += len(data)
        os.fsync(dst.fileno())


def entries(root):
    """Every path below root, directories before their contents."""
    for base, directories, names in os.walk(root):
        directories.sort()
        for name in sorted(directories + names):
            yield os.path.relpath(os.path.join(base, name), root)


def copy_tree(source, target):
    directories = []
    os.makedirs(target, exist_ok=True)
    for name in entries(source):
        a, b = os.path.join(source, name), os.path.join(target, name)
        info = os.lstat(a)
        if stat.S_ISDIR(info.st_mode):
            os.mkdir(b)
            directories.append((a, b, info))
            continue
        if stat.S_ISLNK(info.st_mode):
            os.symlink(os.readlink(a), b)
        elif stat.S_ISREG(info.st_mode):
            copy_file(a, b)
        else:
            raise OSError(f"not a file, directory or link: {a}")
        os.chown(b, info.st_uid, info.st_gid, follow_symlinks=False)
        shutil.copystat(a, b, follow_symlinks=False)
    # Last, deepest first: writing into a directory changes its times.
    for a, b, info in [*reversed(directories), (source, target, os.stat(source))]:
        os.chown(b, info.st_uid, info.st_gid)
        shutil.copystat(a, b)


def differences(source, target, skip=()):
    """What differs below two roots, leaving out the named top-level entries of the target."""
    a_names = sorted(entries(source))
    b_names = sorted(n for n in entries(target) if n.split(os.sep)[0] not in skip)
    if a_names != b_names:
        return [f"names differ: {sorted(set(a_names) ^ set(b_names))[:5]}"]
    found = []
    for name in a_names:
        a, b = os.path.join(source, name), os.path.join(target, name)
        x, y = os.lstat(a), os.lstat(b)
        if (x.st_mode, x.st_uid, x.st_gid) != (y.st_mode, y.st_uid, y.st_gid):
            found.append(f"{name}: type, mode or owner")
        elif stat.S_ISLNK(x.st_mode):
            if os.readlink(a) != os.readlink(b):
                found.append(f"{name}: link target")
        elif stat.S_ISREG(x.st_mode):
            if x.st_size != y.st_size:
                found.append(f"{name}: size")
            elif ranges(a) != ranges(b):
                found.append(f"{name}: extents")
            elif digest(a) != digest(b):
                found.append(f"{name}: content")
    return found


def selftest(directory):
    with tempfile.TemporaryDirectory(dir=directory) as work:
        source = os.path.join(work, "src")
        os.makedirs(os.path.join(source, "sub"))
        with open(os.path.join(source, "sub", "layer.img"), "wb") as handle:
            os.ftruncate(handle.fileno(), 256 << 20)
            for index in range(400):                    # small writes with gaps, like a head
                os.pwrite(handle.fileno(), os.urandom(4096), index * (600 << 10))
            os.pwrite(handle.fileno(), bytes(65536), 250 << 20)     # written zeros
        os.symlink("sub/layer.img", os.path.join(source, "link"))
        ours = os.path.join(work, "ours")
        copy_tree(source, ours)
        results = {"this copy": differences(source, ours)}
        for mode in ("auto", "always"):
            other = os.path.join(work, mode)
            subprocess.run(["cp", "-a", "--reflink=never", f"--sparse={mode}", source, other], check=True)
            results[f"cp --sparse={mode}"] = differences(source, other)
        with open(os.path.join(ours, "sub", "layer.img"), "r+b") as handle:
            first = handle.read(1)
            handle.seek(0)
            handle.write(bytes([first[0] ^ 1]))
        results["one changed byte"] = differences(source, ours)
        for label, found in results.items():
            print(f"{label}: {found or 'identical'}")
        expected = not results.pop("this copy") and all(results.values())
        print("selftest", "passed" if expected else "FAILED")
        return 0 if expected else 1


def copy(source, target):
    if not os.path.isfile(os.path.join(source, "longhorn0", "longhorn-disk.cfg")):
        print(f"STOP: no Longhorn disk under {source}/longhorn0")
        return 1
    if os.listdir(target):
        print(f"STOP: {target} is not empty")
        return 1
    if os.path.lexists(os.path.join(source, "longhorn0", "seaweedfs")):
        print("STOP: the Longhorn disk already has a seaweedfs entry")
        return 1
    seaweedfs = os.path.join(target, "seaweedfs")
    copy_tree(os.path.join(source, "longhorn0"), target)
    copy_tree(os.path.join(source, "seaweedfs"), seaweedfs)
    os.sync()
    status = 0
    for part, found in (("longhorn0", differences(os.path.join(source, "longhorn0"), target, ("seaweedfs",))),
                        ("seaweedfs", differences(os.path.join(source, "seaweedfs"), seaweedfs))):
        print(f"{part}: {found[:20] if found else 'same entries, extents and content'}")
        status = status or (1 if found else 0)
    return status


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "selftest":
        sys.exit(selftest(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == "copy":
        sys.exit(copy(sys.argv[2], sys.argv[3]))
    sys.exit(__doc__)
