"""External asset listing and safe upload endpoints.

Assets live under ``ASSETS_DIR`` and are served by the ``/assets-static`` mount.
Scanning never renames or edits files inside a Live2D model folder: the relative
path of every ``*.model3.json`` (and every file beside it) is preserved exactly.

Uploads are restricted to the allowed suffixes per category, the destination is
resolved with :meth:`Path.resolve` and must stay inside the category directory,
and Live2D ``.zip`` archives are inspected for Zip-Slip entries before anything
is extracted.  Archive folder names are kept verbatim.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile

from app.config import Settings

logger = logging.getLogger(__name__)
router = APIRouter(tags=["assets"])

AssetsCategory = Literal["vrm", "live2d", "room"]

VRM_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".vrm", ".glb", ".vrma"}
)
BACKGROUND_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".webm", ".mp4"}
)
LIVE2D_MODEL_SUFFIX: Final[str] = ".model3.json"
ROOM_EXTENSIONS: Final[frozenset[str]] = frozenset({".glb"})

CATEGORY_EXTENSIONS: Final[dict[str, frozenset[str]]] = {
    "vrm": VRM_EXTENSIONS,
    "live2d": frozenset({".zip"}) | BACKGROUND_EXTENSIONS,
    "room": ROOM_EXTENSIONS,
}

MAX_UPLOAD_BYTES: Final[int] = 512 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES: Final[int] = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES: Final[int] = 10000
_READ_CHUNK_BYTES: Final[int] = 1024 * 1024


def _raise_asset(
    status_code: int,
    code: str,
    message: str,
    detail: str | None = None,
) -> None:
    payload: dict[str, str] = {"code": code, "message": message}
    if detail is not None:
        payload["detail"] = detail
    raise HTTPException(status_code=status_code, detail=payload)


def _assets_dir(request: Request) -> Path:
    settings: Settings = request.app.state.settings
    return settings.assets_dir.resolve()


def _asset_url(relative_path: str) -> str:
    return f"/assets-static/{relative_path}"


def _safe_relative(assets_root: Path, path: Path) -> str | None:
    try:
        return path.resolve().relative_to(assets_root).as_posix()
    except (OSError, ValueError):
        return None


def _scan_tree(
    root: Path,
    assets_root: Path,
    predicate: Any,
) -> list[str]:
    if not root.is_dir():
        return []
    result: list[str] = []
    try:
        candidates = root.rglob("*")
    except OSError:
        return []
    for path in candidates:
        try:
            if not path.is_file() or path.is_symlink():
                continue
        except OSError:
            continue
        if not predicate(path.name):
            continue
        relative = _safe_relative(assets_root, path)
        if relative is not None:
            result.append(relative)
    return sorted(set(result), key=str.casefold)


def _scan_backgrounds(
    live2d_root: Path,
    assets_root: Path,
) -> list[str]:
    if not live2d_root.is_dir():
        return []
    result: list[str] = []
    try:
        children = live2d_root.iterdir()
    except OSError:
        return []
    for path in children:
        try:
            if not path.is_file() or path.is_symlink():
                continue
        except OSError:
            continue
        if Path(path.name).suffix.lower() not in BACKGROUND_EXTENSIONS:
            continue
        relative = _safe_relative(assets_root, path)
        if relative is not None:
            result.append(relative)
    return sorted(set(result), key=str.casefold)


def _scan_live2d_model_assets(
    assets_root: Path,
    model_relative: str,
) -> tuple[list[str], list[str]]:
    """Return sibling Exp3/Animation files for one Live2D model folder."""
    model_dir = (assets_root / model_relative).parent
    expressions = _scan_tree(
        model_dir / "Exp3",
        assets_root,
        lambda name: name.lower().endswith(".exp3.json"),
    )
    motions = _scan_tree(
        model_dir / "Animation",
        assets_root,
        lambda name: name.lower().endswith(".motion3.json"),
    )
    return expressions, motions


def _list_assets(assets_root: Path) -> dict[str, Any]:
    vrm_root = assets_root / "vrm"
    live2d_root = assets_root / "live2d"
    room_root = assets_root / "room"

    vrm_files = _scan_tree(
        vrm_root,
        assets_root,
        lambda name: Path(name).suffix.lower() in VRM_EXTENSIONS,
    )
    live2d_files = _scan_tree(
        live2d_root,
        assets_root,
        lambda name: name.lower().endswith(LIVE2D_MODEL_SUFFIX),
    )
    background_files = _scan_backgrounds(live2d_root, assets_root)
    room_files = _scan_tree(
        room_root,
        assets_root,
        lambda name: Path(name).suffix.lower() in ROOM_EXTENSIONS,
    )

    items: list[dict[str, Any]] = []
    for category, files in (
        ("vrm", vrm_files),
        ("live2d", live2d_files),
        ("background", background_files),
        ("room", room_files),
    ):
        for relative in files:
            item: dict[str, Any] = {
                "category": category,
                "path": relative,
                "url": _asset_url(relative),
            }
            if category == "live2d":
                expressions, motions = _scan_live2d_model_assets(
                    assets_root,
                    relative,
                )
                item["expressions"] = expressions
                item["motions"] = motions
            items.append(item)

    return {
        "vrm": vrm_files,
        "live2d": live2d_files,
        "backgrounds": background_files,
        "room": room_files,
        "rooms": room_files,
        "items": items,
        "count": len(items),
    }


def _validate_filename(
    raw_name: str | None,
    allowed_extensions: frozenset[str],
) -> str:
    if not isinstance(raw_name, str) or not raw_name.strip():
        _raise_asset(400, "INVALID_ASSET_FILENAME", "上传文件名不能为空")
    name = raw_name.strip()
    if name != raw_name:
        _raise_asset(400, "INVALID_ASSET_FILENAME", "上传文件名不能包含首尾空白")
    if (
        name in {".", ".."}
        or name.startswith(".")
        or any(separator in name for separator in ("/", "\\", ":"))
        or any(ord(char) < 32 for char in name)
        or any(char in name for char in '<>:"|?*')
    ):
        _raise_asset(
            400,
            "INVALID_ASSET_FILENAME",
            "上传文件名包含非法路径字符",
        )
    if name.endswith(".") or name.endswith(" "):
        _raise_asset(
            400,
            "INVALID_ASSET_FILENAME",
            "上传文件名不能以点或空格结尾",
        )
    suffix = Path(name).suffix.lower()
    if suffix not in allowed_extensions:
        _raise_asset(
            400,
            "UNSUPPORTED_ASSET_TYPE",
            f"不支持的上传类型 {suffix or '(无后缀)'}",
        )
    return name


def _category_root(assets_root: Path, category: AssetsCategory) -> Path:
    root = (assets_root / category).resolve()
    try:
        root.relative_to(assets_root)
    except ValueError:
        _raise_asset(400, "INVALID_ASSET_PATH", "资产目录超出允许范围")
    root.mkdir(parents=True, exist_ok=True)
    return root


async def _save_upload(file: UploadFile, destination: Path) -> int:
    total = 0
    handle = destination.open("wb")
    try:
        while True:
            chunk = await file.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                _raise_asset(
                    413,
                    "ASSET_TOO_LARGE",
                    "上传文件超过大小限制",
                )
            await asyncio.to_thread(handle.write, chunk)
    finally:
        handle.close()
    if total == 0:
        _raise_asset(400, "EMPTY_ASSET_FILE", "上传文件为空")
    return total


def _validate_zip_member(name: str) -> tuple[PurePosixPath, bool]:
    if not name or "\x00" in name:
        _raise_asset(400, "ZIP_SLIP", "压缩包包含非法成员路径")
    if name.startswith("/") or "\\" in name or ":" in name:
        _raise_asset(400, "ZIP_SLIP", "压缩包包含绝对路径或非法分隔符")
    pure = PurePosixPath(name)
    if any(part == ".." for part in pure.parts):
        _raise_asset(400, "ZIP_SLIP", "压缩包包含目录穿越路径")
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts:
        _raise_asset(400, "ZIP_SLIP", "压缩包包含空成员路径")
    return PurePosixPath(*parts), name.endswith("/")


def _extract_live2d_zip(archive_path: Path, live2d_root: Path) -> list[str]:
    """Validate and extract a Live2D archive, keeping archive folder names.

    Extraction happens inside a staging directory under ``live2d_root``.  Once
    every member has been checked, top-level archive entries are moved into
    ``live2d_root`` only when their names do not collide with existing files or
    folders.  Existing model folders are never overwritten.
    """
    staging = live2d_root / f".upload-{uuid.uuid4().hex}"
    extracted_files: list[str] = []
    try:
        try:
            archive = zipfile.ZipFile(archive_path)
        except (zipfile.BadZipFile, OSError) as exc:
            _raise_asset(400, "INVALID_ZIP", "无法读取压缩包", str(exc))

        with archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                _raise_asset(
                    413,
                    "ZIP_TOO_MANY_ENTRIES",
                    "压缩包包含过多文件",
                )
            if not infos:
                _raise_asset(400, "EMPTY_ARCHIVE", "压缩包为空")

            validated: list[tuple[zipfile.ZipInfo, PurePosixPath, bool]] = []
            declared_size = 0
            for info in infos:
                pure_path, is_directory = _validate_zip_member(info.filename)
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    _raise_asset(
                        400,
                        "ZIP_SLIP",
                        "压缩包不允许包含符号链接",
                    )
                if info.flag_bits & 0x1:
                    _raise_asset(
                        400,
                        "INVALID_ZIP",
                        "压缩包包含加密成员，无法处理",
                    )
                declared_size += int(info.file_size)
                if declared_size > MAX_ZIP_UNCOMPRESSED_BYTES:
                    _raise_asset(
                        413,
                        "ZIP_TOO_LARGE",
                        "压缩包解压后体积超过限制",
                    )
                validated.append((info, pure_path, is_directory))

            if not any(not is_directory for _, _, is_dir in validated):
                _raise_asset(400, "EMPTY_ARCHIVE", "压缩包中没有文件")

            staging.mkdir(parents=True, exist_ok=False)
            written = 0
            for info, pure_path, is_directory in validated:
                target = (staging / Path(*pure_path.parts)).resolve()
                try:
                    target.relative_to(staging.resolve())
                except ValueError:
                    _raise_asset(
                        400,
                        "ZIP_SLIP",
                        "压缩包成员超出解压目录",
                    )
                if is_directory:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("wb") as sink:
                    while True:
                        chunk = source.read(_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_ZIP_UNCOMPRESSED_BYTES:
                            _raise_asset(
                                413,
                                "ZIP_TOO_LARGE",
                                "压缩包解压后体积超过限制",
                            )
                        sink.write(chunk)
                extracted_files.append(pure_path.as_posix())

        top_level = sorted(staging.iterdir(), key=lambda item: item.name)
        if not top_level:
            _raise_asset(400, "EMPTY_ARCHIVE", "压缩包中没有文件")

        for item in top_level:
            if (live2d_root / item.name).exists():
                _raise_asset(
                    409,
                    "ASSET_ALREADY_EXISTS",
                    f"资产目录已存在同名文件或文件夹 {item.name!r}",
                )

        moved: list[tuple[Path, Path]] = []
        try:
            for item in top_level:
                destination = live2d_root / item.name
                item.rename(destination)
                moved.append((item, destination))
        except OSError as exc:
            for source, destination in reversed(moved):
                try:
                    if destination.exists():
                        destination.rename(staging / source.name)
                except OSError:
                    logger.warning(
                        "Could not roll back extracted Live2D entry %s",
                        destination.name,
                    )
            _raise_asset(
                500,
                "ASSET_EXTRACT_FAILED",
                "Live2D 压缩包解压失败",
                str(exc),
            )
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    return extracted_files


@router.get("/assets/list")
async def list_assets(request: Request) -> dict[str, Any]:
    """Scan VRM, Live2D, background and room assets without modifying them."""
    assets_root = _assets_dir(request)
    return await asyncio.to_thread(_list_assets, assets_root)


@router.post("/assets/upload")
async def upload_asset(
    request: Request,
    category: Annotated[AssetsCategory, Query()],
    file: Annotated[UploadFile, File()],
) -> dict[str, Any]:
    """Upload one asset with suffix, traversal and Zip-Slip protection."""
    assets_root = _assets_dir(request)
    allowed = CATEGORY_EXTENSIONS[category]
    filename = _validate_filename(file.filename, allowed)
    root = _category_root(assets_root, category)

    if filename.lower().endswith(".zip") and category == "live2d":
        temp_path = root / f".upload-{uuid.uuid4().hex}.zip"
        try:
            size_bytes = await _save_upload(file, temp_path)
            extracted_files = await asyncio.to_thread(
                _extract_live2d_zip,
                temp_path,
                root,
            )
        finally:
            temp_path.unlink(missing_ok=True)

        models = [
            f"live2d/{relative}"
            for relative in extracted_files
            if relative.lower().endswith(LIVE2D_MODEL_SUFFIX)
        ]
        return {
            "ok": True,
            "category": category,
            "filename": filename,
            "size_bytes": size_bytes,
            "files": [f"live2d/{relative}" for relative in extracted_files],
            "model3_json": models,
        }

    destination = (root / filename).resolve()
    try:
        destination.relative_to(root)
    except ValueError:
        _raise_asset(400, "INVALID_ASSET_PATH", "上传目标超出允许目录")
    if destination.parent != root:
        _raise_asset(400, "INVALID_ASSET_PATH", "上传目标超出允许目录")

    temp_path = root / f".upload-{uuid.uuid4().hex}.tmp"
    try:
        size_bytes = await _save_upload(file, temp_path)
        await asyncio.to_thread(os.replace, temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)

    relative = destination.relative_to(assets_root).as_posix()
    return {
        "ok": True,
        "category": category,
        "filename": filename,
        "path": relative,
        "url": _asset_url(relative),
        "size_bytes": size_bytes,
    }
