from __future__ import annotations
import hashlib, json, os, re, tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

SCHEMA_VERSION = 1
UNITIZATION_VERSION = "v51-cue-unit-v1"


def learning_root(configured: str | None = None) -> Path:
    value = configured or os.environ.get("ENGLISH_LEARNING_ROOT") or os.environ.get("LEARNING_ASSET_ROOT")
    if not value:
        local_settings = Path(__file__).with_name("learning_root.local.json")
        try:
            value = json.loads(local_settings.read_text(encoding="utf-8-sig")).get("learning_root")
        except (OSError, ValueError, TypeError, AttributeError):
            value = None
    return Path(value).expanduser().resolve() if value else (Path.home() / "英语素材库").resolve()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def stable_content_id(namespace: str, source_id: str, source_hash: str, revision: str = "1") -> str:
    raw = "\\0".join((str(namespace).strip().casefold(), str(source_id).strip(), str(source_hash).strip(), str(revision))).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def safe_relative_path(value: str) -> str:
    raw = str(value or "").replace("\\", "/")
    path = PurePosixPath(raw)
    if not raw or path.is_absolute() or ".." in path.parts or any("\x00" in part for part in path.parts) or ":" in path.parts[0]:
        raise ValueError("素材清单含无效相对路径")
    return path.as_posix()


def package_path(root: Path, bucket: str, content_id: str, relative: str | None = None) -> Path:
    if bucket not in {"inbox", "staging", "ready", "mobile_exports"}:
        raise ValueError("素材目录类型不正确")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", str(content_id)) or content_id in {".", ".."}:
        raise ValueError("素材 ID 不正确")
    root_path = Path(root).resolve()
    bucket_path = root_path / bucket
    base = bucket_path / content_id
    if bucket_path.is_symlink() or base.is_symlink():
        raise ValueError("素材目录不允许通过符号链接访问")
    candidate = base if relative is None else base.joinpath(*PurePosixPath(safe_relative_path(relative)).parts)
    current = root_path
    parts = (bucket, content_id, *(() if relative is None else PurePosixPath(safe_relative_path(relative)).parts))
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("素材包不允许通过符号链接访问文件")
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(base.resolve(strict=False))
    except ValueError as error:
        raise ValueError("素材路径超出资源包目录") from error
    return resolved


def inspect_asset(package_dir: Path, role: str, relative_path: str) -> dict[str, Any]:
    relative_path = safe_relative_path(relative_path)
    raw_path = Path(package_dir).joinpath(*PurePosixPath(relative_path).parts)
    if raw_path.is_symlink():
        raise ValueError("素材文件不允许通过符号链接访问")
    path = raw_path.resolve()
    try:
        path.relative_to(Path(package_dir).resolve())
    except ValueError as error:
        raise ValueError("素材路径超出资源包目录") from error
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"素材文件不存在或不是普通文件：{relative_path}")
    return {"role": str(role), "relative_path": relative_path, "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def write_manifest(package_dir: Path, manifest: dict[str, Any]) -> Path:
    raw_package_dir = Path(package_dir)
    if raw_package_dir.is_symlink():
        raise ValueError("素材目录不允许通过符号链接访问")
    package_dir = raw_package_dir.resolve()
    manifest = dict(manifest)
    manifest["schema_version"] = SCHEMA_VERSION
    manifest.setdefault("unitization_version", UNITIZATION_VERSION)
    manifest.setdefault("content_revision", "1")
    manifest.setdefault("translation_revision", 0)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", str(manifest.get("content_id", ""))):
        raise ValueError("素材清单缺少合法 content_id")
    assets = manifest.get("assets", [])
    if not isinstance(assets, list):
        raise ValueError("素材清单 assets 必须是数组")
    for asset in assets:
        rel = safe_relative_path(asset.get("relative_path", ""))
        raw_path = package_dir.joinpath(*PurePosixPath(rel).parts)
        if raw_path.is_symlink():
            raise ValueError(f"素材不允许通过符号链接访问：{rel}")
        path = raw_path.resolve()
        path.relative_to(package_dir)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"素材文件不可用：{rel}")
        asset["relative_path"] = rel
        asset["bytes"] = path.stat().st_size
        asset["sha256"] = sha256_file(path)
    package_dir.mkdir(parents=True, exist_ok=True)
    destination = package_dir / "manifest.json"
    fd, temp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=package_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, destination)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return destination


def load_manifest(package_dir: Path, verify_assets: bool = True) -> dict[str, Any]:
    package_dir = Path(package_dir).resolve()
    path = package_dir / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or int(data.get("schema_version", 0)) != SCHEMA_VERSION:
        raise ValueError("不支持的素材清单版本")
    if package_dir.name != str(data.get("content_id", "")):
        raise ValueError("素材目录与 content_id 不一致")
    for asset in data.get("assets", []):
        rel = safe_relative_path(asset.get("relative_path", ""))
        target = package_dir.joinpath(*PurePosixPath(rel).parts).resolve()
        target.relative_to(package_dir)
        if verify_assets:
            if not target.is_file() or target.is_symlink():
                raise ValueError(f"素材缺失：{rel}")
            if target.stat().st_size != int(asset.get("bytes", -1)) or sha256_file(target) != asset.get("sha256"):
                raise ValueError(f"素材校验失败：{rel}")
    return data


def list_packages(root: Path, bucket: str, ready_only: bool = False) -> list[dict[str, Any]]:
    base = Path(root).resolve() / bucket
    if not base.is_dir():
        return []
    results = []
    for directory in sorted(base.iterdir(), key=lambda item: item.name.casefold()):
        if not directory.is_dir() or directory.is_symlink():
            continue
        try:
            item = load_manifest(directory, verify_assets=True)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if ready_only and (item.get("status") != "ready" or not item.get("ready_for_reading")):
            continue
        results.append(item)
    return results


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with Path(path).open("r", encoding="utf-8-sig") as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"JSONL 第 {line_no} 行必须是对象")
            rows.append(value)
    return rows


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            for item in rows:
                stream.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
