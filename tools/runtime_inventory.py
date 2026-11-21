"""Archive the notices and native-file inventory of a locked Python runtime, offline."""
import argparse
import base64
import hashlib
import json
import re
import sysconfig
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def locked_packages(lock):
    packages = {}
    for line in lock.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([\w.-]+)==([^\s]+)\s+--hash=sha256:([a-f0-9]{64})", line)
        if not match:
            raise ValueError(f"Expected one pinned wheel and SHA-256 per line: {line}")
        name, version, digest = match.groups()
        name = re.sub(r"[-_.]+", "-", name).lower()
        if name in packages:
            raise ValueError(f"Duplicate package in lock: {name}")
        packages[name] = (version, digest)
    if not packages:
        raise ValueError("The lock file contains no packages")
    return packages


def write_inventory(lock, output):
    packages = locked_packages(lock)
    report = {
        "scope": "Python distributions pinned in the lock. External tools, drivers and models are outside this inventory.",
        "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
        "packages": [],
    }
    archive = ZipFile(output, "x", compression=ZIP_DEFLATED)
    try:
        with archive:
            for name, (version, wheel_hash) in sorted(packages.items()):
                dist = distribution(name)
                if dist.version != version or not dist.files:
                    raise ValueError(f"{name}: expected {version} and an installed file record, found {dist.version}")
                metadata = dist.metadata
                entry = {
                    "name": name, "version": version, "expected_wheel_sha256": wheel_hash,
                    "project_urls": metadata.get_all("Project-URL", []),
                    "homepage": metadata.get("Home-page"),
                    "license_expression": metadata.get("License-Expression"),
                    "license_text_from_metadata": metadata.get("License"),
                    "license_classifiers": [c for c in metadata.get_all("Classifier", []) if c.startswith("License ::")],
                    "native_files": [], "model_files": [], "notices": [],
                }
                declared = set(metadata.get_all("License-File", []))
                package_root = Path(dist.locate_file("")).resolve()
                scripts = Path(sysconfig.get_path("scripts")).resolve()
                for file in sorted(dist.files):
                    path = Path(file)
                    if "__pycache__" in path.parts:
                        continue
                    notice = (".dist-info/licenses/" in file.as_posix().lower() or
                              re.match(r"^(licen[cs]es?|copying|copyright|notices?|ofl|third[-_ ]?party[-_ ]?(?:licen[cs]es?|notices?))(?:$|[-.])", path.name, re.I) or
                              any(file.as_posix().endswith(".dist-info/" + item) for item in declared))
                    native = path.suffix.lower() in {".dll", ".pyd", ".exe", ".so", ".dylib"}
                    model = path.suffix.lower() in {".onnx", ".safetensors", ".gguf", ".pt", ".tflite"}
                    if not (native or notice or model):
                        continue
                    installed = Path(dist.locate_file(file)).resolve()
                    if not installed.is_relative_to(package_root) and installed.parent != scripts:
                        raise ValueError(f"{name}: unexpected installed file location: {file}")
                    if notice:
                        contents = installed.read_bytes()
                        digest = hashlib.sha256(contents).digest()
                    else:
                        with installed.open("rb") as stream:
                            digest = hashlib.file_digest(stream, "sha256").digest()
                    checked = file.hash is not None and file.hash.mode == "sha256"
                    if checked and base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != file.hash.value:
                        raise ValueError(f"{name}: installed file differs from its RECORD: {file}")
                    record = {"path": file.as_posix(), "sha256": digest.hex(), "bytes": installed.stat().st_size,
                              "verified_against_installed_record": checked}
                    if native:
                        entry["native_files"].append(record)
                    if model:
                        entry["model_files"].append(record)
                    if notice:
                        member = f"notices/{name}/{len(entry['notices']):03d}-{path.name}"
                        archive.writestr(member, contents)
                        entry["notices"].append({**record, "archive_member": member})
                report["packages"].append(entry)
            archive.writestr("inventory.json", json.dumps(report, ensure_ascii=False, indent=2))
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path)
    parser.add_argument("output", type=Path, help="New ZIP path")
    args = parser.parse_args()
    inventory = write_inventory(args.lock, args.output)
    print(f"Archived {len(inventory['packages'])} package records to {args.output}")
