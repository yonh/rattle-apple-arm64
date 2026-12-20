#!/usr/bin/env python3
# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

"""Content-addressed reuse for stage0.sh work directories.

The compiler's own output names are structural, not content-addressed.  This
small boundary tool is the only place that decides when a structural output may
be reused: a crate's key covers the target, limits, evaluator and compiler sources,
the manifest prefix below it, and every `.rt` file stage0 reads for that crate.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

HERE = Path(__file__).resolve().parent
RATTLE = HERE.parents[1]
COMMON_INPUTS = [
    "reference",
    "logic",
    "compiler",
    "bootstrap",
    "antt",
]
LIMIT_VARS = [
    "MAX_TYPE_DEPTH",
    "SEARCH_DEPTH",
    "MAX_MACRO_DEPTH",
    "SOURCE_BYTES",
]


def update_file(hasher, root, path):
    rel = path.relative_to(root).as_posix()
    hasher.update(rel.encode() + b"\0")
    update_file_contents(hasher, path)


def update_file_contents(hasher, path):
    with path.open("rb") as data:
        for block in iter(lambda: data.read(1024 * 1024), b""):
            hasher.update(block)
    hasher.update(b"\0")


def common_fingerprint(antt):
    h = hashlib.sha256()
    if not Path(antt).is_file():
        raise SystemExit(f"stage0 cache: cannot run {antt}: no such file")
    # Evaluation semantics come from the evaluator's sources, so those are
    # hashed directly, except its build output: target/ is platform-dependent,
    # and entries are meant to move across machines. `antt --version` cannot
    # key them: its stamp covers rustc -vV, the target triple and the linker's
    # build id, which all differ across platforms by construction. The final
    # executable's byte-level proof still runs on every use.
    evaluator = RATTLE.parent / "antt"
    for base, dirs, files in os.walk(evaluator, followlinks=True):
        dirs[:] = sorted(d for d in dirs if d not in ("target", "__pycache__"))
        for file in sorted(files):
            path = Path(base) / file
            if path.is_file() and not file.endswith(".pyc"):
                update_file(h, evaluator, path)
    for name in LIMIT_VARS:
        h.update(name.encode() + b"=" + os.environ.get(name, "").encode() + b"\0")
    for name in ("SKIPPED", "UNCOMPILED"):
        value = os.environ.get(name, "")
        h.update(name.encode() + b"=" + value.encode() + b"\0")
        if value and Path(value).is_file():
            update_file_contents(h, Path(value))
    # The theorem templates are assembly-time inputs only: assemble.sh copies
    # them into the work directory once the pieces exist, and no crate's
    # compilation reads them. Editing them must not invalidate entries, so
    # they are left out of the key. Soundness does not rest on this choice:
    # the final executable's byte-level proof runs on every use, and a wrong
    # carry-over fails there rather than silently.
    proof_templates = {"bootstrap/Compiled.antt", "bootstrap/arm64/Compiled.antt"}
    for name in COMMON_INPUTS:
        root = RATTLE / name
        for base, dirs, files in os.walk(root, followlinks=True):
            # Bytecode is derived from sources the walk already covers. It
            # appears whenever cache.py is imported instead of run, and its
            # bytes embed volatile metadata, so it must not key the cache.
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for file in sorted(files):
                path = Path(base) / file
                rel = path.relative_to(RATTLE).as_posix()
                if path.is_file() and not file.endswith(".pyc") and rel not in proof_templates:
                    update_file(h, RATTLE, path)
    return h.hexdigest()


def read_manifest(path):
    rows = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) < 2:
            raise SystemExit(f"stage0 cache: malformed manifest line: {line}")
        rows.append((fields[0], fields[1], fields[2:]))
    names = [name for name, _, _ in rows]
    if len(names) != len(set(names)):
        raise SystemExit("stage0 cache: duplicate crate name in manifest")
    return rows


def crate_source_fingerprint(manifest_path, root_name):
    h = hashlib.sha256()
    root = (manifest_path.parent / root_name).resolve()
    folder = root.parent
    for base, dirs, files in os.walk(folder):
        dirs.sort()
        for file in sorted(files):
            if not file.endswith(".rt"):
                continue
            path = Path(base) / file
            update_file(h, folder, path)
    return h.hexdigest()


def keys_for(manifest, target, common):
    keys = {}
    cumulative = hashlib.sha256()
    cumulative.update(b"target\0" + target.encode() + b"\0")
    cumulative.update(b"common\0" + common.encode() + b"\0")
    manifest_path = Path(manifest).resolve()
    for name, root, dependencies in read_manifest(manifest_path):
        own = hashlib.sha256()
        own.update(name.encode() + b"\0")
        own.update("\0".join(dependencies).encode() + b"\0")
        root_path = (manifest_path.parent / root).resolve()
        own.update(root_path.name.encode() + b"\0")
        own.update(crate_source_fingerprint(manifest_path, root).encode() + b"\0")
        cumulative.update(own.digest())
        keys[name] = cumulative.hexdigest()
    return keys


def workdir(work, target):
    return Path(work) / target if target != "linux" else Path(work)


def count_of(path):
    with path.open("r") as data:
        head = data.read(200)
    match = re.match(r"record \{failures = \[\]; count = ([0-9]+)", head)
    return int(match.group(1)) if match else None


def mir_start(name):
    if not name.startswith("Mir") or "." in name:
        return None
    try:
        return int(name[3:])
    except ValueError:
        return None


def output_names(work, crate, start, end):
    names = []
    patterns = (
        lambda n: re.fullmatch(r"Syntax[0-9]+_" + re.escape(crate), n),
        lambda n: re.fullmatch(r"Part[0-9]+_" + re.escape(crate), n),
        lambda n: n in {"Imported_" + crate, "Crate_" + crate},
    )
    for name in os.listdir(work):
        if "." in name:
            continue
        if any(match(name) for match in patterns):
            names.append(name)
            continue
        start_id = mir_start(name)
        if start_id is not None and start <= start_id < end:
            names.append(name)
    return sorted(names)


def link_or_copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as data:
        for block in iter(lambda: data.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def save(args):
    manifest, work, target, cache_dir = Path(args[0]), Path(args[1]), args[2], Path(args[3])
    work = workdir(work, target)
    if not work.is_dir():
        return 0
    rows = read_manifest(manifest)
    common = common_fingerprint(os.environ.get("ANTT", "antt"))
    input_record = work / ".stage0-cache-common"
    if not input_record.is_file() or input_record.read_text().strip() != common:
        print("stage0 cache: compiler inputs changed during the run; not saving", file=sys.stderr)
        return 0
    keys = keys_for(manifest, target, common)
    starts = {}
    for name, _, _ in rows:
        path = work / f"Crate_{name}"
        if path.exists():
            starts[name] = count_of(path)
    ordered = [name for name, _, _ in rows if starts.get(name) is not None]
    for index, crate in enumerate(ordered):
        start = starts[crate]
        if index + 1 < len(ordered):
            end = starts[ordered[index + 1]]
        else:
            ends = work / "Ends"
            if not ends.exists():
                continue
            values = [int(it) for it in re.findall(r"[0-9]+", ends.read_text())]
            if not values:
                continue
            end = values[-1]
        names = output_names(work, crate, start, end)
        if not names:
            continue
        destination = cache_dir / target / keys[crate]
        tmp = cache_dir / target / (keys[crate] + f".{os.getpid()}.tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        metadata = {"crate": crate, "files": {}}
        for name in names:
            for rel in (name, f"src/{name}.antt"):
                source = work / rel
                if not source.is_file():
                    continue
                link_or_copy(source, tmp / rel)
                metadata["files"][rel] = {
                    "sha256": checksum(source),
                    "size": source.stat().st_size,
                }
        (tmp / "metadata.json").write_text(json.dumps(metadata, sort_keys=True, indent=2))
        try:
            os.replace(tmp, destination)
        except OSError:
            shutil.rmtree(tmp)
    return 0


def restore(args):
    manifest, work, target, cache_dir = Path(args[0]), Path(args[1]), args[2], Path(args[3])
    rows = read_manifest(manifest)
    common = common_fingerprint(os.environ.get("ANTT", "antt"))
    keys = keys_for(manifest, target, common)
    work = workdir(work, target)
    work.mkdir(parents=True, exist_ok=True)
    (work / ".stage0-cache-common").write_text(common + "\n")
    restored = 0
    modules = set()
    for crate, _, _ in rows:
        source_dir = cache_dir / target / keys[crate]
        metadata_path = source_dir / "metadata.json"
        if not metadata_path.is_file():
            continue
        metadata = json.loads(metadata_path.read_text())
        for rel, expected in sorted(metadata["files"].items()):
            source = source_dir / rel
            if not source.is_file() or source.stat().st_size != expected["size"]:
                break
            if checksum(source) != expected["sha256"]:
                break
        else:
            for rel in metadata["files"]:
                link_or_copy(source_dir / rel, work / rel)
                if rel.startswith("src/") and rel.endswith(".antt"):
                    modules.add("pub mod " + rel[len("src/"):-len(".antt")])
            restored += 1
    if modules:
        (work / "src").mkdir(parents=True, exist_ok=True)
        lib = work / "src/Lib.antt"
        if lib.exists():
            modules.update(lib.read_text().splitlines())
        lib.write_text("".join(sorted(line + "\n" for line in modules)))
    print(f"stage0 cache: restored {restored} crate(s)", file=sys.stderr)
    return 0


def main():
    if len(sys.argv) != 6 or sys.argv[1] not in {"save", "restore"}:
        print("usage: cache.py save|restore CRATES WORK TARGET CACHE_DIR", file=sys.stderr)
        return 2
    if sys.argv[1] == "save":
        return save(sys.argv[2:])
    return restore(sys.argv[2:])


if __name__ == "__main__":
    raise SystemExit(main())
