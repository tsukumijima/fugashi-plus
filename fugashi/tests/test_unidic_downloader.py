from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import sysconfig
import threading
import types
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fugashi.cli import download_unidic_cli
from fugashi.unidic import (
    DEFAULT_UNIDIC_VERSION,
    ZIP_DEFLATED64,
    download_unidic,
    get_installed_unidic_version,
    list_unidic_versions,
    resolve_unidic_release,
)


def _make_dummy_dict_files() -> dict[str, bytes]:
    return {
        "sys.dic": b"SYS_DIC_PAYLOAD_" * 64,
        "char.bin": b"CHAR_BIN_PAYLOAD",
        "matrix.bin": b"MATRIX_BIN_PAYLOAD",
        "unk.dic": b"UNK_DIC_PAYLOAD",
        "dicrc": b"cost-factor = 800\n",
    }


def _build_standard_zip(files: dict[str, bytes], prefix: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(f"{prefix}{name}", content)
    return buf.getvalue()


def _build_deflate64_zip(files: dict[str, bytes], prefix: str = "", corrupt_crc: bool = False) -> bytes:
    """Build a valid ZIP archive using Deflate64 (compression method 9)."""
    inflate64 = pytest.importorskip("inflate64")
    local_parts: list[bytes] = []
    central_parts: list[bytes] = []
    offset = 0

    for name, raw in files.items():
        arcname = f"{prefix}{name}".encode()
        deflater = inflate64.Deflater()
        compressed = deflater.deflate(raw) + deflater.flush()
        crc = zlib.crc32(raw) & 0xFFFFFFFF
        if corrupt_crc:
            crc ^= 0x1

        local_header = struct.pack(
            "<4sHHHHHIIIHH",
            b"PK\x03\x04",
            21,  # version needed to extract (Deflate64)
            0,  # flags
            ZIP_DEFLATED64,
            0,
            0,
            crc,
            len(compressed),
            len(raw),
            len(arcname),
            0,
        )
        local_entry = local_header + arcname + compressed
        local_parts.append(local_entry)

        central_header = struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02",
            21,
            21,
            0,
            ZIP_DEFLATED64,
            0,
            0,
            crc,
            len(compressed),
            len(raw),
            len(arcname),
            0,
            0,
            0,
            0,
            0,
            offset,
        )
        central_parts.append(central_header + arcname)
        offset += len(local_entry)

    central_dir = b"".join(central_parts)
    eocd = struct.pack(
        "<4sHHHHIIH",
        b"PK\x05\x06",
        0,
        0,
        len(files),
        len(files),
        len(central_dir),
        offset,
        0,
    )
    return b"".join(local_parts) + central_dir + eocd


class _RangeTestServer:
    """Local HTTP server supporting Range requests and injected faults."""

    def __init__(
        self,
        payload: bytes,
        *,
        truncate_first_at: int | None = None,
        fail_status_once: int | None = None,
        always_status: int | None = None,
        etag: str | None = '"unidic-test-v1"',
        second_payload: bytes | None = None,
        second_etag: str | None = None,
    ) -> None:
        self.payload = payload
        self.truncate_first_at = truncate_first_at
        self.fail_status_once = fail_status_once
        self.always_status = always_status
        self.etag = etag
        self.second_payload = second_payload
        self.second_etag = second_etag
        self.requests_seen: list[dict[str, Any]] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                req_index = len(outer.requests_seen)
                range_header = self.headers.get("Range")
                if_range_header = self.headers.get("If-Range")
                outer.requests_seen.append(
                    {
                        "path": self.path,
                        "range": range_header,
                        "if_range": if_range_header,
                    }
                )

                if outer.always_status is not None:
                    self.send_response(outer.always_status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if outer.fail_status_once is not None and req_index == 0:
                    self.send_response(outer.fail_status_once)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                use_second = req_index > 0 and outer.second_payload is not None
                data = outer.second_payload if use_second else outer.payload
                assert data is not None
                current_etag = outer.second_etag if use_second else outer.etag
                total = len(data)
                if_range_matches = (
                    if_range_header is None
                    or (current_etag is not None and if_range_header == current_etag)
                )
                if range_header and range_header.startswith("bytes=") and if_range_matches:
                    start = int(range_header[6:].split("-")[0])
                    if start >= total:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.end_headers()
                        return
                    chunk = data[start:]
                    self.send_response(206)
                    if current_etag is not None:
                        self.send_header("ETag", current_etag)
                    self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                self.send_response(200)
                if current_etag is not None:
                    self.send_header("ETag", current_etag)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                if outer.truncate_first_at is not None and req_index == 0:
                    self.wfile.write(data[: outer.truncate_first_at])
                    return
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/unidic.zip"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _RangeTestServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_list_and_resolve_versions() -> None:
    cwj_releases = list_unidic_versions(corpus="cwj")
    csj_releases = list_unidic_versions(corpus="csj")
    lite_releases = list_unidic_versions(edition="lite")
    full_releases = list_unidic_versions(edition="full")
    assert cwj_releases and all(r.corpus == "cwj" for r in cwj_releases)
    assert csj_releases and all(r.corpus == "csj" for r in csj_releases)
    assert lite_releases and all(r.edition == "lite" for r in lite_releases)
    assert full_releases and all(r.edition == "full" for r in full_releases)

    default_release = resolve_unidic_release()
    assert default_release.version == DEFAULT_UNIDIC_VERSION
    assert resolve_unidic_release("latest") == default_release

    latest_full = resolve_unidic_release("latest-full")
    assert latest_full.corpus == default_release.corpus
    assert latest_full.edition == "full"
    assert resolve_unidic_release(default_release.version, edition="full") == latest_full

    csj_latest = resolve_unidic_release("latest", corpus="csj")
    assert csj_latest.corpus == "csj"
    assert csj_latest.edition == "lite"
    assert resolve_unidic_release("csj-latest-full") == resolve_unidic_release(
        "latest", corpus="csj", edition="full"
    )

    # Alias normalization and '+'-tagged versions must resolve cleanly.
    assert resolve_unidic_release("3.1.0+2021-08-31") == resolve_unidic_release("cwj-3.1.0")
    assert resolve_unidic_release("2.3.0+2020-10-08") == resolve_unidic_release(
        "cwj-2.3.0+2020-10-08"
    )
    assert resolve_unidic_release("3.0.1.1", corpus="csj").corpus == "csj"
    blank = resolve_unidic_release("blank")
    assert blank.corpus is None and blank.edition is None

    # Conflicting corpus/edition arguments and unknown versions must be rejected.
    with pytest.raises(ValueError):
        resolve_unidic_release("unknown-9.9.9")
    with pytest.raises(ValueError):
        resolve_unidic_release(csj_latest.version, corpus="cwj")
    with pytest.raises(ValueError):
        resolve_unidic_release(latest_full.version, edition="lite")
    with pytest.raises(ValueError):
        resolve_unidic_release("blank", corpus="cwj")
    with pytest.raises(ValueError):
        resolve_unidic_release("cwj-2.3.0", edition="full")
    with pytest.raises(ValueError):
        resolve_unidic_release("2.3.0-lite")


def test_download_idempotent_and_subdir_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("requests")
    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files, prefix="unidic-cwj-202512/")

    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release

        def fake_resolve(*args: Any, **kwargs: Any) -> Any:
            rel = orig_resolve(*args, **kwargs)
            return type(rel)(
                version=rel.version,
                corpus=rel.corpus,
                edition=rel.edition,
                label=rel.label,
                url=srv.url,
            )

        monkeypatch.setattr("fugashi.unidic.resolve_unidic_release", fake_resolve)
        dest = tmp_path / "dicdir"
        progress_events: list[tuple[int, int | None]] = []

        installed = download_unidic(
            "latest",
            dest_dir=dest,
            progress_callback=lambda cur, total: progress_events.append((cur, total)),
        )
        assert installed == dest.resolve()
        assert get_installed_unidic_version(dest) == "cwj-202512"
        assert (dest / "sys.dic").read_bytes() == files["sys.dic"]
        assert (dest / "mecabrc").is_file()
        assert len(srv.requests_seen) == 1
        assert progress_events[-1] == (len(archive), len(archive))

        # Second call with force=False must not hit the network.
        installed_again = download_unidic("latest", dest_dir=dest)
        assert installed_again == dest.resolve()
        assert len(srv.requests_seen) == 1

        # force=True re-downloads cleanly.
        download_unidic("latest", dest_dir=dest, force=True)
        assert len(srv.requests_seen) == 2


def test_download_resumes_truncated_stream_and_retries_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    monkeypatch.setattr("fugashi.unidic.time.sleep", lambda _: None)
    monkeypatch.setattr("fugashi.unidic._DOWNLOAD_CHUNK_SIZE", 64)
    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files)

    # Partial transfer on first request -> Range resume on second request.
    with _RangeTestServer(archive, truncate_first_at=len(archive) // 2) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        dest = tmp_path / "resumed"
        download_unidic("cwj-202512", dest_dir=dest, retries=3)
        assert len(srv.requests_seen) == 2
        assert srv.requests_seen[1]["range"] is not None
        assert srv.requests_seen[1]["range"].startswith("bytes=")
        assert (dest / "sys.dic").read_bytes() == files["sys.dic"]

    # Transient 503 on first request -> retried and succeeds.
    with _RangeTestServer(archive, fail_status_once=503) as srv:
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        dest = tmp_path / "retried"
        download_unidic("cwj-202512", dest_dir=dest, retries=3)
        assert len(srv.requests_seen) == 2
        assert (dest / "sys.dic").read_bytes() == files["sys.dic"]

    # Non-retryable 404 fails immediately on first attempt.
    with _RangeTestServer(archive, always_status=404) as srv:
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        with pytest.raises(RuntimeError):
            download_unidic("cwj-202512", dest_dir=tmp_path / "notfound", retries=3)
        assert len(srv.requests_seen) == 1


def test_deflate64_extraction_and_crc_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    pytest.importorskip("inflate64")
    files = _make_dummy_dict_files()
    archive = _build_deflate64_zip(files, prefix="unidic-csj-202512-full/")

    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="csj-202512-full",
                corpus="csj",
                edition="full",
                label="UniDic CSJ 202512 (full)",
                url=srv.url,
            ),
        )
        dest = tmp_path / "deflate64_dic"
        download_unidic("csj-202512-full", dest_dir=dest)
        assert get_installed_unidic_version(dest) == "csj-202512-full"
        for name, expected in files.items():
            assert (dest / name).read_bytes() == expected

    corrupted = _build_deflate64_zip(files, corrupt_crc=True)
    with _RangeTestServer(corrupted) as srv:
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="csj-202512-full",
                corpus="csj",
                edition="full",
                label="UniDic CSJ 202512 (full)",
                url=srv.url,
            ),
        )
        with pytest.raises(zipfile.BadZipFile):
            download_unidic("csj-202512-full", dest_dir=tmp_path / "corrupt_dic")


def test_zip_slip_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("requests")
    archive = _build_standard_zip({"../escape.txt": b"evil"})
    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        with pytest.raises(ValueError):
            download_unidic("cwj-202512", dest_dir=tmp_path / "safe_dic")
        assert not (tmp_path / "escape.txt").exists()


def test_cli_list_and_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("requests")
    download_unidic_cli(["--list", "--corpus", "csj"])
    out = capsys.readouterr().out
    assert all(r.version in out for r in list_unidic_versions(corpus="csj"))
    assert all(r.version not in out for r in list_unidic_versions(corpus="cwj"))

    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files)
    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="csj-202512",
                corpus="csj",
                edition="lite",
                label="UniDic CSJ 202512",
                url=srv.url,
            ),
        )
        dest = tmp_path / "cli_dic"
        download_unidic_cli(["--version", "latest", "--corpus", "csj", "--dest", str(dest), "--quiet"])
        assert get_installed_unidic_version(dest) == "csj-202512"

        # --force must still succeed even if the existing version file is corrupt UTF-8.
        (dest / "version").write_bytes(b"\xff\xfe\x00")
        download_unidic_cli(
            ["--version", "latest", "--corpus", "csj", "--dest", str(dest), "--force", "--quiet"]
        )
        assert get_installed_unidic_version(dest) == "csj-202512"


def test_refuses_non_empty_non_dictionary_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    user_dir = tmp_path / "user_files"
    user_dir.mkdir()
    user_csv = user_dir / "important.csv"
    user_csv.write_text("keep,me\n", encoding="utf-8")

    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files)
    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        for force in (False, True):
            with pytest.raises(FileExistsError):
                download_unidic("cwj-202512", dest_dir=user_dir, force=force)
        assert user_csv.read_text(encoding="utf-8") == "keep,me\n"
        assert len(srv.requests_seen) == 0


def test_missing_mecabrc_invalidates_installed_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files)
    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        dest = tmp_path / "dic_repair"
        download_unidic("cwj-202512", dest_dir=dest)
        assert get_installed_unidic_version(dest) == "cwj-202512"

        (dest / "mecabrc").unlink()
        assert get_installed_unidic_version(dest) is None

        download_unidic("cwj-202512", dest_dir=dest)
        assert (dest / "mecabrc").is_file()
        assert get_installed_unidic_version(dest) == "cwj-202512"
        assert len(srv.requests_seen) == 2


def test_symlinked_default_dicdir_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    pkg_dir = tmp_path / "unidic_pkg"
    external_dir = tmp_path / "external_dic"
    pkg_dir.mkdir()
    external_dir.mkdir()
    dicdir_link = pkg_dir / "dicdir"
    try:
        dicdir_link.symlink_to(external_dir, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are not permitted in this environment")

    fake_unidic = types.ModuleType("unidic")
    fake_unidic.__file__ = str(pkg_dir / "__init__.py")
    monkeypatch.setitem(sys.modules, "unidic", fake_unidic)

    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files)
    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="blank",
                corpus=None,
                edition=None,
                label="Blank",
                url=srv.url,
            ),
        )
        installed = download_unidic("blank")
        assert installed == external_dir.resolve()
        assert dicdir_link.is_symlink()
        assert get_installed_unidic_version() == "blank"
        assert list(pkg_dir.glob(".*backup*")) == []


def test_concurrent_installs_do_not_nest_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    files_a = _make_dummy_dict_files()
    files_b = dict(_make_dummy_dict_files(), **{"sys.dic": b"SYS_DIC_B_" * 64})
    archive_a = _build_standard_zip(files_a, prefix="unidic-a/")
    archive_b = _build_standard_zip(files_b, prefix="unidic-b/")

    with _RangeTestServer(archive_a) as srv_a, _RangeTestServer(archive_b) as srv_b:
        orig_resolve = resolve_unidic_release

        def fake_resolve(version: str = "latest", **kw: Any) -> Any:
            rel = orig_resolve(version, **kw)
            return type(rel)(
                version=rel.version,
                corpus=rel.corpus,
                edition=rel.edition,
                label=rel.label,
                url=srv_a.url if rel.version == "blank" else srv_b.url,
            )

        monkeypatch.setattr("fugashi.unidic.resolve_unidic_release", fake_resolve)
        dest = tmp_path / "shared_dic"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda v: download_unidic(v, dest_dir=dest), ["blank", "cwj-2.1.2"])
            )
        assert results == [dest.resolve(), dest.resolve()]
        assert get_installed_unidic_version(dest) in {"blank", "cwj-2.1.2"}
        assert not (dest / "unidic-a").exists()
        assert not (dest / "unidic-b").exists()


def test_if_range_mismatch_restarts_download_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("requests")
    monkeypatch.setattr("fugashi.unidic.time.sleep", lambda _: None)
    monkeypatch.setattr("fugashi.unidic._DOWNLOAD_CHUNK_SIZE", 64)

    files_v1 = _make_dummy_dict_files()
    files_v2 = dict(_make_dummy_dict_files(), **{"sys.dic": b"UPDATED_V2_" * 64})
    archive_v1 = _build_standard_zip(files_v1)
    archive_v2 = _build_standard_zip(files_v2)

    with _RangeTestServer(
        archive_v1,
        truncate_first_at=len(archive_v1) // 2,
        etag='"v1"',
        second_payload=archive_v2,
        second_etag='"v2"',
    ) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        dest = tmp_path / "if_range_dic"
        download_unidic("cwj-202512", dest_dir=dest, retries=3)
        assert len(srv.requests_seen) == 2
        assert srv.requests_seen[1]["if_range"] == '"v1"'
        assert (dest / "sys.dic").read_bytes() == files_v2["sys.dic"]


def test_deflate64_preserves_disabled_gil_on_free_threaded_python(tmp_path: Path) -> None:
    if sysconfig.get_config_var("Py_GIL_DISABLED") != 1:
        pytest.skip("Not a free-threaded Python build")
    pytest.importorskip("requests")
    pytest.importorskip("inflate64")

    files = _make_dummy_dict_files()
    archive_path = tmp_path / "sample_d64.zip"
    archive_path.write_bytes(_build_deflate64_zip(files))

    env = os.environ.copy()
    env.pop("PYTHON_GIL", None)
    script = (
        "import sys; from pathlib import Path; "
        "from fugashi.unidic import _extract_zip_archive; "
        "sys.exit(1) if sys._is_gil_enabled() else None; "
        "_extract_zip_archive(Path(sys.argv[1]), Path(sys.argv[2])); "
        "sys.exit(2) if sys._is_gil_enabled() else None"
    )
    out_dir = tmp_path / "extracted_ft"
    proc = subprocess.run(
        [sys.executable, "-c", script, str(archive_path), str(out_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (out_dir / "sys.dic").read_bytes() == files["sys.dic"]


def test_get_unidic_dir_does_not_execute_unidic_init(tmp_path: Path) -> None:
    fake_pkg = tmp_path / "unidic"
    fake_pkg.mkdir()
    (fake_pkg / "__init__.py").write_text(
        "raise RuntimeError('unidic.__init__ must not be executed')\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{tmp_path}{os.pathsep}{existing_pp}" if existing_pp else str(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from fugashi.unidic import get_unidic_dir; print(get_unidic_dir())",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert Path(proc.stdout.strip()) == (fake_pkg / "dicdir").resolve()


def test_already_installed_succeeds_without_write_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("POSIX non-root chmod test")
    pytest.importorskip("requests")

    parent_dir = tmp_path / "readonly_parent"
    parent_dir.mkdir()
    dest = parent_dir / "dicdir"
    files = _make_dummy_dict_files()
    archive = _build_standard_zip(files)

    with _RangeTestServer(archive) as srv:
        orig_resolve = resolve_unidic_release
        monkeypatch.setattr(
            "fugashi.unidic.resolve_unidic_release",
            lambda *a, **kw: type(orig_resolve(*a, **kw))(
                version="cwj-202512",
                corpus="cwj",
                edition="lite",
                label="UniDic CWJ 202512",
                url=srv.url,
            ),
        )
        download_unidic("cwj-202512", dest_dir=dest)

        # Simulate a Docker/system site-packages install where the app runs non-root.
        lock_file = parent_dir / f".{dest.name}.lock"
        if lock_file.exists():
            lock_file.chmod(0o444)
        parent_dir.chmod(0o555)
        try:
            assert download_unidic("cwj-202512", dest_dir=dest) == dest.resolve()
            assert len(srv.requests_seen) == 1
        finally:
            parent_dir.chmod(0o755)
            if lock_file.exists():
                lock_file.chmod(0o644)
