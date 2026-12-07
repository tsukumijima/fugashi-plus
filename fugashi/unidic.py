"""Downloader and version registry for official UniDic dictionaries."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Optional


CorpusName = Literal["cwj", "csj"]
EditionName = Literal["lite", "full"]
ProgressCallback = Callable[[int, Optional[int]], None]

NINJAL_ARCHIVE_BASE_URL = "https://clrd.ninjal.ac.jp/unidic_archive"
COTONOHA_MIRROR_BASE_URL = "https://cotonoha-dic.s3-ap-northeast-1.amazonaws.com"
ZIP_DEFLATED64 = 9
_LOCAL_FILE_HEADER_SIGNATURE = b"PK\x03\x04"
_LOCAL_FILE_HEADER_SIZE = 30
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024
_EXTRACT_CHUNK_SIZE = 256 * 1024
_REQUIRED_DICTIONARY_FILES = (
    "sys.dic",
    "char.bin",
    "matrix.bin",
    "unk.dic",
    "dicrc",
)
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_LATEST_RELEASE_TAG = "202512"
DEFAULT_UNIDIC_VERSION = "cwj-202512"

_INSTALL_LOCKS_GUARD = threading.Lock()
_INSTALL_LOCKS: dict[Path, threading.Lock] = {}

_DEFLATE64_SUBPROCESS_SCRIPT = """
import struct
import sys
import zlib
from pathlib import Path

try:
    import inflate64
except ImportError:
    sys.stderr.write("MISSING_INFLATE64\\n")
    raise SystemExit(2)

archive_path = Path(sys.argv[1])
header_offset = int(sys.argv[2])
compress_size = int(sys.argv[3])
file_size = int(sys.argv[4])
expected_crc = int(sys.argv[5])
entry_name = sys.argv[6]
target_path = Path(sys.argv[7])
chunk_size = int(sys.argv[8])

with archive_path.open("rb") as fp:
    fp.seek(header_offset)
    local_header = fp.read(30)
    if len(local_header) != 30 or local_header[:4] != b"PK\\x03\\x04":
        sys.stderr.write(f"Invalid local file header for ZIP entry {entry_name!r}.\\n")
        raise SystemExit(3)
    filename_len, extra_len = struct.unpack("<HH", local_header[26:30])
    fp.seek(header_offset + 30 + filename_len + extra_len)

    inflater = inflate64.Inflater()
    remaining = compress_size
    written = 0
    crc = 0

    with target_path.open("wb") as dst:
        while remaining > 0:
            chunk = fp.read(min(chunk_size, remaining))
            if not chunk:
                sys.stderr.write(
                    f"Unexpected EOF while reading Deflate64 entry {entry_name!r}.\\n"
                )
                raise SystemExit(3)
            remaining -= len(chunk)
            decompressed = inflater.inflate(chunk)
            if decompressed:
                dst.write(decompressed)
                written += len(decompressed)
                crc = zlib.crc32(decompressed, crc)

if not inflater.eof:
    sys.stderr.write(
        f"Deflate64 stream did not reach EOF for entry {entry_name!r}.\\n"
    )
    raise SystemExit(3)
if written != file_size:
    sys.stderr.write(
        f"Decompressed size mismatch for {entry_name!r}: "
        f"expected {file_size}, got {written}.\\n"
    )
    raise SystemExit(3)
if (crc & 0xFFFFFFFF) != expected_crc:
    sys.stderr.write(
        f"CRC32 mismatch for {entry_name!r}: "
        f"expected {expected_crc:#010x}, got {crc & 0xFFFFFFFF:#010x}.\\n"
    )
    raise SystemExit(3)
""".strip()


@dataclass(frozen=True)
class UnidicRelease:
    """Metadata describing a UniDic release archive."""

    version: str
    corpus: CorpusName | None
    edition: EditionName | None
    label: str
    url: str


_RAW_RELEASES: tuple[UnidicRelease, ...] = (
    # CWJ (Contemporary Written Japanese)
    UnidicRelease(
        version="cwj-202512",
        corpus="cwj",
        edition="lite",
        label="UniDic CWJ 202512",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2512/unidic-cwj-202512.zip",
    ),
    UnidicRelease(
        version="cwj-202512-full",
        corpus="cwj",
        edition="full",
        label="UniDic CWJ 202512 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2512/unidic-cwj-202512_full.zip",
    ),
    UnidicRelease(
        version="cwj-202302",
        corpus="cwj",
        edition="lite",
        label="UniDic CWJ 202302",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2302/unidic-cwj-202302.zip",
    ),
    UnidicRelease(
        version="cwj-202302-full",
        corpus="cwj",
        edition="full",
        label="UniDic CWJ 202302 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2302/unidic-cwj-202302_full.zip",
    ),
    UnidicRelease(
        version="cwj-3.1.1",
        corpus="cwj",
        edition="lite",
        label="UniDic CWJ 3.1.1",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/cwj/3.1.1/unidic-cwj-3.1.1.zip",
    ),
    UnidicRelease(
        version="cwj-3.1.1-full",
        corpus="cwj",
        edition="full",
        label="UniDic CWJ 3.1.1 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/cwj/3.1.1/unidic-cwj-3.1.1-full.zip",
    ),
    # Prefer the cotonoha S3 mirror for CWJ 3.1.0 (lite) to reduce load on NINJAL.
    UnidicRelease(
        version="cwj-3.1.0",
        corpus="cwj",
        edition="lite",
        label="UniDic CWJ 3.1.0 (cotonoha mirror)",
        url=f"{COTONOHA_MIRROR_BASE_URL}/unidic-3.1.0.zip",
    ),
    UnidicRelease(
        version="cwj-3.1.0-full",
        corpus="cwj",
        edition="full",
        label="UniDic CWJ 3.1.0 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/cwj/3.1.0/unidic-cwj-3.1.0-full.zip",
    ),
    # Patched 2.3.0 snapshot distributed by unidic-py via the cotonoha S3 mirror.
    UnidicRelease(
        version="cwj-2.3.0+2020-10-08",
        corpus="cwj",
        edition="lite",
        label="UniDic CWJ 2.3.0+2020-10-08 (patched, cotonoha mirror)",
        url=f"{COTONOHA_MIRROR_BASE_URL}/unidic.zip",
    ),
    UnidicRelease(
        version="cwj-2.3.0",
        corpus="cwj",
        edition=None,
        label="UniDic CWJ 2.3.0",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/cwj/2.3.0/unidic-cwj-2.3.0.zip",
    ),
    UnidicRelease(
        version="cwj-2.2.0",
        corpus="cwj",
        edition=None,
        label="UniDic CWJ 2.2.0",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/cwj/2.2.0/unidic-cwj-2.2.0.zip",
    ),
    UnidicRelease(
        version="cwj-2.1.2",
        corpus="cwj",
        edition="lite",
        label="UniDic CWJ 2.1.2",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/cwj/2.1.2/unidic-mecab-2.1.2_bin.zip",
    ),
    # CSJ (Corpus of Spontaneous Japanese)
    UnidicRelease(
        version="csj-202512",
        corpus="csj",
        edition="lite",
        label="UniDic CSJ 202512",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2512/unidic-csj-202512.zip",
    ),
    UnidicRelease(
        version="csj-202512-full",
        corpus="csj",
        edition="full",
        label="UniDic CSJ 202512 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2512/unidic-csj-202512_full.zip",
    ),
    UnidicRelease(
        version="csj-202302",
        corpus="csj",
        edition="lite",
        label="UniDic CSJ 202302",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2302/unidic-csj-202302.zip",
    ),
    UnidicRelease(
        version="csj-202302-full",
        corpus="csj",
        edition="full",
        label="UniDic CSJ 202302 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/2302/unidic-csj-202302_full.zip",
    ),
    UnidicRelease(
        version="csj-3.1.1",
        corpus="csj",
        edition="lite",
        label="UniDic CSJ 3.1.1",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/3.1.1/unidic-csj-3.1.1.zip",
    ),
    UnidicRelease(
        version="csj-3.1.1-full",
        corpus="csj",
        edition="full",
        label="UniDic CSJ 3.1.1 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/3.1.1/unidic-csj-3.1.1-full.zip",
    ),
    UnidicRelease(
        version="csj-3.1.0",
        corpus="csj",
        edition="lite",
        label="UniDic CSJ 3.1.0",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/3.1.0/unidic-csj-3.1.0.zip",
    ),
    UnidicRelease(
        version="csj-3.1.0-full",
        corpus="csj",
        edition="full",
        label="UniDic CSJ 3.1.0 (full)",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/3.1.0/unidic-csj-3.1.0-full.zip",
    ),
    UnidicRelease(
        version="csj-3.0.1.1",
        corpus="csj",
        edition=None,
        label="UniDic CSJ 3.0.1.1",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/3.0.1.1/unidic-csj-3.0.1.1.zip",
    ),
    UnidicRelease(
        version="csj-3.0.1",
        corpus="csj",
        edition=None,
        label="UniDic CSJ 3.0.1",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/3.0.1/unidic-csj-3.0.1.zip",
    ),
    UnidicRelease(
        version="csj-2.3.0",
        corpus="csj",
        edition=None,
        label="UniDic CSJ 2.3.0",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/2.3.0/unidic-csj-2.3.0.zip",
    ),
    UnidicRelease(
        version="csj-2.2.0",
        corpus="csj",
        edition=None,
        label="UniDic CSJ 2.2.0",
        url=f"{NINJAL_ARCHIVE_BASE_URL}/csj/2.2.0/unidic-csj-2.2.0.zip",
    ),
    # Special minimal dictionary compatible with unidic-py's blank target.
    UnidicRelease(
        version="blank",
        corpus=None,
        edition=None,
        label="Blank dummy dictionary (for testing)",
        url="https://www.dampfkraft.com/unidic-blank.zip",
    ),
)

UNIDIC_VERSIONS: MappingProxyType[str, UnidicRelease] = MappingProxyType(
    {release.version: release for release in _RAW_RELEASES}
)

_VERSION_ALIASES: MappingProxyType[str, str] = MappingProxyType(
    {
        "3.1.0+2021-08-31": "cwj-3.1.0",
        "cwj-3.1.0+2021-08-31": "cwj-3.1.0",
    }
)


def list_unidic_versions(
    *,
    corpus: CorpusName | None = None,
    edition: EditionName | None = None,
) -> tuple[UnidicRelease, ...]:
    """Return available UniDic releases, optionally filtered by corpus or edition."""
    if corpus is not None and corpus not in ("cwj", "csj"):
        raise ValueError(f"Unsupported corpus: {corpus!r}. Expected 'cwj' or 'csj'.")
    if edition is not None and edition not in ("lite", "full"):
        raise ValueError(f"Unsupported edition: {edition!r}. Expected 'lite' or 'full'.")

    return tuple(
        release
        for release in _RAW_RELEASES
        if (corpus is None or release.corpus == corpus)
        and (edition is None or release.edition == edition)
    )


def resolve_unidic_release(
    version: str = "latest",
    *,
    corpus: CorpusName | None = None,
    edition: EditionName | None = None,
) -> UnidicRelease:
    """Resolve a version string or alias into a concrete :class:`UnidicRelease`.

    Supported forms include canonical keys (e.g. ``'cwj-202512'``,
    ``'csj-202512-full'``, ``'cwj-3.1.0'``, ``'cwj-2.3.0+2020-10-08'``,
    ``'cwj-2.1.2'``, ``'blank'``), aliases (``'latest'``, ``'latest-full'``,
    ``'cwj-latest'``, ``'csj-latest-full'``, ``'3.1.0+2021-08-31'``), and bare
    release tags (``'202512'``, ``'202302'``, ``'3.1.1'``, ``'3.1.0'``,
    ``'2.3.0+2020-10-08'``, ``'2.3.0'``, ``'2.2.0'``, ``'2.1.2'``) combined
    with ``corpus`` / ``edition``.
    """
    if corpus is not None and corpus not in ("cwj", "csj"):
        raise ValueError(f"Unsupported corpus: {corpus!r}. Expected 'cwj' or 'csj'.")
    if edition is not None and edition not in ("lite", "full"):
        raise ValueError(f"Unsupported edition: {edition!r}. Expected 'lite' or 'full'.")

    normalized = version.strip().lower().replace("_", "-")
    if not normalized:
        raise ValueError("UniDic version must not be empty.")
    normalized = _VERSION_ALIASES.get(normalized, normalized)

    # Direct match against canonical keys
    if normalized in UNIDIC_VERSIONS:
        release = UNIDIC_VERSIONS[normalized]
        if corpus is not None and release.corpus != corpus:
            if release.corpus is None:
                raise ValueError(
                    f"Version {version!r} is not associated with a corpus "
                    f"and cannot be combined with corpus={corpus!r}."
                )
            raise ValueError(
                f"Version {version!r} belongs to corpus {release.corpus!r}, "
                f"which conflicts with corpus={corpus!r}."
            )
        if edition is not None and release.edition != edition:
            if edition == "full" and f"{normalized}-full" in UNIDIC_VERSIONS:
                return UNIDIC_VERSIONS[f"{normalized}-full"]
            if release.edition is None:
                raise ValueError(
                    f"Version {version!r} does not have separate 'lite'/'full' editions "
                    f"and cannot be combined with edition={edition!r}."
                )
            raise ValueError(
                f"Version {version!r} is edition {release.edition!r}, "
                f"which conflicts with edition={edition!r}."
            )
        return release

    parsed_corpus: CorpusName | None = None
    parsed_edition: EditionName | None = None
    remainder = normalized

    if remainder.startswith("cwj-"):
        parsed_corpus = "cwj"
        remainder = remainder[4:]
    elif remainder.startswith("csj-"):
        parsed_corpus = "csj"
        remainder = remainder[4:]

    if remainder.endswith("-full"):
        parsed_edition = "full"
        remainder = remainder[:-5]
    elif remainder.endswith("-lite"):
        parsed_edition = "lite"
        remainder = remainder[:-5]

    if parsed_corpus is not None and corpus is not None and parsed_corpus != corpus:
        raise ValueError(
            f"Version {version!r} specifies corpus {parsed_corpus!r}, "
            f"which conflicts with corpus={corpus!r}."
        )
    if parsed_edition is not None and edition is not None and parsed_edition != edition:
        raise ValueError(
            f"Version {version!r} specifies edition {parsed_edition!r}, "
            f"which conflicts with edition={edition!r}."
        )

    resolved_corpus: CorpusName = parsed_corpus or corpus or "cwj"
    resolved_edition: EditionName | None = parsed_edition or edition
    resolved_tag = _LATEST_RELEASE_TAG if remainder == "latest" else remainder

    candidate_key = f"{resolved_corpus}-{resolved_tag}"
    if resolved_edition == "full":
        candidate_key = f"{candidate_key}-full"

    if candidate_key not in UNIDIC_VERSIONS:
        valid_keys = ", ".join(UNIDIC_VERSIONS.keys())
        raise ValueError(
            f"Unknown UniDic version {version!r}. "
            f"Use 'latest', 'latest-full', or one of: {valid_keys}."
        )

    release = UNIDIC_VERSIONS[candidate_key]
    if resolved_edition is not None and release.edition != resolved_edition:
        raise ValueError(
            f"Version {version!r} does not have a separate {resolved_edition!r} edition."
        )
    return release


def get_unidic_dir(dest_dir: str | Path | None = None) -> Path:
    """Return the UniDic installation directory.

    When ``dest_dir`` is omitted, resolves ``dicdir`` inside the installed
    ``unidic`` package so that :class:`fugashi.Tagger` picks it up automatically.
    """
    if dest_dir is not None:
        return Path(dest_dir).expanduser().resolve()

    loaded_unidic = sys.modules.get("unidic")
    if loaded_unidic is not None:
        unidic_file = getattr(loaded_unidic, "__file__", None)
        if unidic_file is not None:
            return (Path(unidic_file).resolve().parent / "dicdir").resolve()
        dicdir = getattr(loaded_unidic, "DICDIR", None)
        if dicdir is not None:
            return Path(dicdir).resolve()

    # Locate the unidic package without executing unidic/__init__.py, which reads
    # dicdir/version at import time and would crash if that marker file is corrupt.
    spec = importlib.util.find_spec("unidic")
    if spec is None:
        raise ModuleNotFoundError(
            "The 'unidic' package is required when dest_dir is not specified. "
            "Install it with: pip install 'fugashi-plus[unidic]'"
        )
    if spec.submodule_search_locations:
        pkg_root = Path(next(iter(spec.submodule_search_locations))).resolve()
        return (pkg_root / "dicdir").resolve()
    if spec.origin is not None:
        return (Path(spec.origin).resolve().parent / "dicdir").resolve()
    raise RuntimeError("Could not determine the installation directory of the 'unidic' package.")


def _has_required_dictionary_files(dicdir: Path) -> bool:
    return all((dicdir / name).is_file() for name in _REQUIRED_DICTIONARY_FILES)


def _get_install_lock(target_dir: Path) -> threading.Lock:
    with _INSTALL_LOCKS_GUARD:
        lock = _INSTALL_LOCKS.get(target_dir)
        if lock is None:
            lock = threading.Lock()
            _INSTALL_LOCKS[target_dir] = lock
        return lock


@contextmanager
def _destination_lock(target_dir: Path) -> Iterator[None]:
    """Serialize installations to ``target_dir`` across threads and processes."""
    thread_lock = _get_install_lock(target_dir)
    with thread_lock:
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        lock_path = target_dir.parent / f".{target_dir.name}.lock"
        with lock_path.open("a+b") as lock_file:
            if sys.platform == "win32":
                import msvcrt

                lock_file.seek(0)
                if lock_file.tell() == 0 and lock_path.stat().st_size == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _validate_destination_dir(target_dir: Path) -> None:
    """Ensure ``target_dir`` is safe to replace without deleting unrelated user files."""
    if not target_dir.exists() and not target_dir.is_symlink():
        return
    if target_dir.is_symlink() or not target_dir.is_dir():
        raise FileExistsError(
            f"Destination path {target_dir} already exists and is not a directory."
        )
    if not any(target_dir.iterdir()):
        return
    if _has_required_dictionary_files(target_dir):
        return
    raise FileExistsError(
        f"Destination directory {target_dir} is not empty and does not contain "
        "a valid UniDic dictionary. Choose an empty directory or remove existing files first."
    )


def get_installed_unidic_version(
    dest_dir: str | Path | None = None,
) -> str | None:
    """Return the installed UniDic version string if a valid dictionary exists."""
    dicdir = get_unidic_dir(dest_dir)
    if not _has_required_dictionary_files(dicdir) or not (dicdir / "mecabrc").is_file():
        return None
    version_file = dicdir / "version"
    if not version_file.is_file():
        return None
    try:
        installed = version_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return installed or None


def _parse_content_range(header_value: str | None) -> tuple[int, int, int] | None:
    if not header_value:
        return None
    match = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+)$", header_value.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _extract_resume_validator(headers: object) -> str | None:
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    etag = getter("ETag")
    if isinstance(etag, str):
        etag_stripped = etag.strip()
        if etag_stripped and not etag_stripped.startswith("W/"):
            return etag_stripped
    # RFC 9110 section 13.1.5: Last-Modified may only be used for If-Range when
    # Date is present and at least 1 second later than Last-Modified.
    last_modified = getter("Last-Modified")
    date_header = getter("Date")
    if isinstance(last_modified, str) and isinstance(date_header, str):
        lm_stripped = last_modified.strip()
        date_stripped = date_header.strip()
        if lm_stripped and date_stripped:
            try:
                lm_dt = parsedate_to_datetime(lm_stripped)
                date_dt = parsedate_to_datetime(date_stripped)
            except (TypeError, ValueError):
                return None
            if (date_dt - lm_dt).total_seconds() >= 1.0:
                return lm_stripped
    return None


def _download_archive(
    url: str,
    dest_path: Path,
    *,
    timeout: float,
    retries: int,
    progress_callback: ProgressCallback | None,
) -> None:
    try:
        import requests
    except ImportError as exc:
        raise ModuleNotFoundError(
            "The 'requests' package is required to download UniDic. "
            "Install it with: pip install 'fugashi-plus[unidic]'"
        ) from exc

    connect_timeout = min(timeout, 15.0)
    request_timeout = (connect_timeout, timeout)
    expected_total: int | None = None
    resume_validator: str | None = None
    last_error: Exception | None = None

    with requests.Session() as session:
        for attempt in range(1, retries + 1):
            existing_size = dest_path.stat().st_size if dest_path.exists() else 0
            headers: dict[str, str] = {}
            if existing_size > 0:
                if resume_validator is not None:
                    headers["Range"] = f"bytes={existing_size}-"
                    headers["If-Range"] = resume_validator
                else:
                    # Restart cleanly when the server provided no strong ETag or Last-Modified
                    # so partial retries cannot splice bytes from a replaced archive.
                    dest_path.unlink(missing_ok=True)
                    existing_size = 0

            try:
                with session.get(
                    url,
                    headers=headers,
                    stream=True,
                    timeout=request_timeout,
                ) as response:
                    if response.status_code == 416 and existing_size > 0:
                        if expected_total is not None and existing_size == expected_total:
                            if progress_callback is not None:
                                progress_callback(existing_size, expected_total)
                            return
                        dest_path.unlink(missing_ok=True)
                        resume_validator = None
                        last_error = RuntimeError(
                            f"Server returned HTTP 416 for {url}; restarting download."
                        )
                        continue

                    if response.status_code not in (200, 206):
                        response.raise_for_status()

                    is_partial = response.status_code == 206 and existing_size > 0
                    if is_partial:
                        parsed_range = _parse_content_range(
                            response.headers.get("Content-Range")
                        )
                        if parsed_range is None or parsed_range[0] != existing_size:
                            dest_path.unlink(missing_ok=True)
                            resume_validator = None
                            raise OSError(
                                f"Invalid Content-Range while resuming {url}: "
                                f"{response.headers.get('Content-Range')!r}."
                            )
                        _, _, expected_total = parsed_range
                        downloaded = existing_size
                        mode = "ab"
                    else:
                        content_length = response.headers.get("Content-Length")
                        expected_total = int(content_length) if content_length else None
                        # Discard any stale partial bytes before recording the new validator
                        # so an interruption cannot pair old bytes with the new archive's ETag.
                        dest_path.unlink(missing_ok=True)
                        resume_validator = _extract_resume_validator(response.headers)
                        downloaded = 0
                        mode = "wb"

                    if progress_callback is not None:
                        progress_callback(downloaded, expected_total)

                    with dest_path.open(mode) as fh:
                        for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                            if chunk:
                                fh.write(chunk)
                                downloaded += len(chunk)
                                if progress_callback is not None:
                                    progress_callback(downloaded, expected_total)

                actual_size = dest_path.stat().st_size
                if expected_total is not None and actual_size != expected_total:
                    raise OSError(
                        f"Incomplete download for {url}: received {actual_size} of "
                        f"{expected_total} bytes."
                    )
                if actual_size == 0:
                    raise OSError(f"Downloaded archive from {url} is empty.")
                return

            except (requests.RequestException, OSError) as exc:
                last_error = exc
                status_code = (
                    exc.response.status_code
                    if isinstance(exc, requests.HTTPError) and exc.response is not None
                    else None
                )
                if status_code is not None and status_code not in _RETRYABLE_STATUS_CODES:
                    raise RuntimeError(
                        f"Failed to download UniDic from {url} (HTTP {status_code})."
                    ) from exc

                if attempt == retries:
                    break
                time.sleep(min(2.0 ** (attempt - 1), 16.0))

    raise RuntimeError(
        f"Failed to download UniDic from {url} after {retries} attempt(s): {last_error}"
    ) from last_error


def _safe_extract_path(extract_root: Path, member_name: str) -> Path:
    resolved_root = extract_root.resolve()
    target_path = (resolved_root / member_name).resolve()
    try:
        target_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"Unsafe path in ZIP archive: {member_name!r}") from exc
    return target_path


def _is_gil_disabled() -> bool:
    is_gil_enabled = getattr(sys, "_is_gil_enabled", None)
    return callable(is_gil_enabled) and not is_gil_enabled()


def _extract_deflate64_in_subprocess(
    archive_path: Path,
    info: zipfile.ZipInfo,
    target_path: Path,
) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _DEFLATE64_SUBPROCESS_SCRIPT,
            str(archive_path),
            str(info.header_offset),
            str(info.compress_size),
            str(info.file_size),
            str(info.CRC),
            info.filename,
            str(target_path),
            str(_EXTRACT_CHUNK_SIZE),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return
    err_text = proc.stderr.strip()
    if proc.returncode == 2:
        raise ModuleNotFoundError(
            "The 'inflate64' package is required to extract Deflate64-compressed "
            "UniDic archives. Install it with: pip install 'fugashi-plus[unidic]'"
        )
    if proc.returncode == 3:
        raise zipfile.BadZipFile(
            err_text or f"Invalid Deflate64 ZIP entry {info.filename!r}."
        )
    raise RuntimeError(
        f"Deflate64 extraction failed for {info.filename!r}: {err_text or f'exit code {proc.returncode}'}"
    )


def _extract_deflate64_member(
    archive_path: Path,
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    target_path: Path,
) -> None:
    # Isolate inflate64 inside a child process when the caller is running with the
    # GIL disabled so importing a non-free-threaded inflate64 build cannot re-enable
    # the GIL in the host process.
    if _is_gil_disabled() and bool(sys.executable):
        _extract_deflate64_in_subprocess(archive_path, info, target_path)
        return

    # Delay importing inflate64 until a Deflate64 entry is actually encountered
    # so standard Deflate archives and normal imports avoid loading C extensions.
    try:
        import inflate64  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ModuleNotFoundError(
            "The 'inflate64' package is required to extract Deflate64-compressed "
            "UniDic archives. Install it with: pip install 'fugashi-plus[unidic]'"
        ) from exc

    if zf.fp is None:
        raise zipfile.BadZipFile("Underlying ZIP file stream is closed.")

    zf.fp.seek(info.header_offset)
    local_header = zf.fp.read(_LOCAL_FILE_HEADER_SIZE)
    if (
        len(local_header) != _LOCAL_FILE_HEADER_SIZE
        or local_header[:4] != _LOCAL_FILE_HEADER_SIGNATURE
    ):
        raise zipfile.BadZipFile(
            f"Invalid local file header for ZIP entry {info.filename!r}."
        )

    filename_len, extra_len = struct.unpack("<HH", local_header[26:30])
    zf.fp.seek(info.header_offset + _LOCAL_FILE_HEADER_SIZE + filename_len + extra_len)

    inflater = inflate64.Inflater()
    remaining = info.compress_size
    written = 0
    crc = 0

    with target_path.open("wb") as dst:
        while remaining > 0:
            chunk = zf.fp.read(min(_EXTRACT_CHUNK_SIZE, remaining))
            if not chunk:
                raise zipfile.BadZipFile(
                    f"Unexpected EOF while reading Deflate64 entry {info.filename!r}."
                )
            remaining -= len(chunk)
            decompressed = inflater.inflate(chunk)
            if decompressed:
                dst.write(decompressed)
                written += len(decompressed)
                crc = zlib.crc32(decompressed, crc)

    if not inflater.eof:
        raise zipfile.BadZipFile(
            f"Deflate64 stream did not reach EOF for entry {info.filename!r}."
        )
    if written != info.file_size:
        raise zipfile.BadZipFile(
            f"Decompressed size mismatch for {info.filename!r}: "
            f"expected {info.file_size}, got {written}."
        )
    if (crc & 0xFFFFFFFF) != info.CRC:
        raise zipfile.BadZipFile(
            f"CRC32 mismatch for {info.filename!r}: "
            f"expected {info.CRC:#010x}, got {crc & 0xFFFFFFFF:#010x}."
        )


def _extract_zip_archive(archive_path: Path, extract_root: Path) -> None:
    extract_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            target_path = _safe_extract_path(extract_root, info.filename)
            if info.is_dir():
                target_path.mkdir(parents=True, exist_ok=True)
                continue

            target_path.parent.mkdir(parents=True, exist_ok=True)
            if info.compress_type == ZIP_DEFLATED64:
                _extract_deflate64_member(archive_path, zf, info, target_path)
            else:
                with zf.open(info, "r") as src, target_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=_EXTRACT_CHUNK_SIZE)


def _locate_extracted_dictionary_dir(extract_root: Path) -> Path:
    if (extract_root / "sys.dic").is_file():
        return extract_root

    for child in sorted(extract_root.iterdir()):
        if child.is_dir() and (child / "sys.dic").is_file():
            return child

    raise RuntimeError(
        "Extracted archive does not contain a valid UniDic dictionary ('sys.dic' not found)."
    )


def _replace_directory_atomically(source_dir: Path, target_dir: Path) -> None:
    _validate_destination_dir(target_dir)

    backup_dir: Path | None = None
    if target_dir.exists():
        backup_dir = (
            target_dir.parent
            / f".{target_dir.name}.backup.{os.getpid()}.{time.time_ns()}.{uuid.uuid4().hex[:8]}"
        )
        try:
            target_dir.rename(backup_dir)
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot replace existing dictionary directory {target_dir}. "
                "Ensure no active MeCab Tagger instance is using files in that directory."
            ) from exc

    published = False
    try:
        # Use Path.rename() instead of shutil.move() so a concurrently created
        # target_dir raises OSError instead of nesting source_dir inside it.
        source_dir.rename(target_dir)
        published = True
    except BaseException:
        if (
            not published
            and backup_dir is not None
            and (backup_dir.exists() or backup_dir.is_symlink())
        ):
            if not target_dir.exists() and not target_dir.is_symlink():
                backup_dir.rename(target_dir)
            elif backup_dir.is_symlink():
                backup_dir.unlink()
            else:
                shutil.rmtree(backup_dir, ignore_errors=True)
        raise
    else:
        if backup_dir is not None and (backup_dir.exists() or backup_dir.is_symlink()):
            try:
                if backup_dir.is_symlink():
                    backup_dir.unlink()
                else:
                    shutil.rmtree(backup_dir)
            except OSError:
                # Publication already succeeded; leave cleanup failure non-fatal
                # (e.g. lingering Windows file handles on the old backup directory).
                pass


def download_unidic(
    version: str = "latest",
    *,
    corpus: CorpusName | None = None,
    edition: EditionName | None = None,
    dest_dir: str | Path | None = None,
    force: bool = False,
    timeout: float = 60.0,
    retries: int = 3,
    progress_callback: ProgressCallback | None = None,
) -> Path:
    """Ensure the requested NINJAL UniDic dictionary is downloaded and installed.

    This function is idempotent by default: if the target directory already
    contains a valid dictionary matching the resolved version and ``force`` is
    ``False``, no network request is performed and the directory path is
    returned immediately.

    Args:
        version: Version key or alias such as ``'latest'`` (default, resolves to
            ``'cwj-202512'``), ``'latest-full'``, ``'cwj-202512-full'``,
            ``'csj-202512'``, or ``'3.1.0'``.
        corpus: Optional corpus selector (``'cwj'`` or ``'csj'``).
        edition: Optional edition selector (``'lite'`` or ``'full'``).
        dest_dir: Destination directory for dictionary files. When omitted,
            installs into the ``dicdir`` directory of the ``unidic`` package.
        force: Re-download and overwrite even if the requested version is
            already installed.
        timeout: Per-request read timeout in seconds.
        retries: Maximum number of download attempts before raising.
        progress_callback: Optional callback invoked as
            ``callback(downloaded_bytes, total_bytes)`` during download.

    Returns:
        The :class:`pathlib.Path` to the installed UniDic dictionary directory.
    """
    if timeout <= 0:
        raise ValueError("timeout must be positive.")
    if retries < 1:
        raise ValueError("retries must be at least 1.")

    release = resolve_unidic_release(version, corpus=corpus, edition=edition)
    target_dir = get_unidic_dir(dest_dir)

    # Fast-path before taking the lock so already-installed dictionaries work
    # even when the parent directory (e.g. site-packages in Docker) is read-only.
    if not force and get_installed_unidic_version(target_dir) == release.version:
        return target_dir

    with _destination_lock(target_dir):
        if not force and get_installed_unidic_version(target_dir) == release.version:
            return target_dir

        _validate_destination_dir(target_dir)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        temp_root = Path(
            tempfile.mkdtemp(prefix=".unidic_download_", dir=str(target_dir.parent))
        )
        try:
            archive_path = temp_root / f"unidic-{release.version}.zip"
            _download_archive(
                release.url,
                archive_path,
                timeout=timeout,
                retries=retries,
                progress_callback=progress_callback,
            )

            extract_root = temp_root / "extracted"
            _extract_zip_archive(archive_path, extract_root)
            archive_path.unlink(missing_ok=True)

            source_dir = _locate_extracted_dictionary_dir(extract_root)
            missing_files = [
                name
                for name in _REQUIRED_DICTIONARY_FILES
                if not (source_dir / name).is_file()
            ]
            if missing_files:
                raise RuntimeError(
                    "Extracted UniDic archive is missing required files: "
                    f"{', '.join(missing_files)}."
                )

            (source_dir / "version").write_text(f"{release.version}\n", encoding="utf-8")
            mecabrc_path = source_dir / "mecabrc"
            if not mecabrc_path.exists():
                mecabrc_path.write_text("# This is a dummy file.\n", encoding="utf-8")

            _replace_directory_atomically(source_dir, target_dir)
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    return target_dir


__all__ = [
    "COTONOHA_MIRROR_BASE_URL",
    "DEFAULT_UNIDIC_VERSION",
    "NINJAL_ARCHIVE_BASE_URL",
    "UNIDIC_VERSIONS",
    "CorpusName",
    "EditionName",
    "ProgressCallback",
    "UnidicRelease",
    "download_unidic",
    "get_installed_unidic_version",
    "get_unidic_dir",
    "list_unidic_versions",
    "resolve_unidic_release",
]
