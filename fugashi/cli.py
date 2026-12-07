from __future__ import annotations

import argparse
import fileinput
import sys
from collections.abc import Sequence

from fugashi import GenericTagger, Tagger, build_dictionary
from fugashi.unidic import (
    DEFAULT_UNIDIC_VERSION,
    download_unidic,
    get_installed_unidic_version,
    get_unidic_dir,
    list_unidic_versions,
    resolve_unidic_release,
)


def main():
    """
    This is a simple wrapper for fugashi so you can test it from the command line.
    Like the mecab binary, it treats each line of stdin as one sentence. You can
    pass tagger arguments here too.
    """
    args = " ".join(sys.argv[1:])

    # This should work if you specify a different dictionary,
    # but it should also work with the pip unidic.
    # Try the GenericTagger and then try the Unidic tagger.
    try:
        tagger = GenericTagger(args, quiet=True)
    except RuntimeError:
        tagger = Tagger(args)

    for line in fileinput.input([]):
        print(tagger.parse(line.strip()))


def info():
    """Print configuration info."""
    args = " ".join(sys.argv[1:])
    try:
        tagger = GenericTagger(args, quiet=True)
    except RuntimeError:
        tagger = Tagger(args)
    # TODO get the fugashi version here too
    print("Fugashi dictionary info:")
    print("-----")
    for di in tagger.dictionary_info:
        for field in "version size charset filename".split():
            print((field + ":").ljust(10), di[field])
        print("-----")


def build_dict():
    """EXPERIMENTAL A wrapper for MeCab's user dictionary building command.

    This also defaults to utf8.
    """
    # TODO simplify using pip-installed dictionaries as base
    args = sys.argv[0] + " -f utf8 -t utf8 " + " ".join(sys.argv[1:])
    print(args)
    build_dictionary(args)


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024.0 or unit == "GiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def _build_download_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fugashi-download-unidic",
        description="Download and install official NINJAL UniDic dictionaries (2.1.2 and later) or blank.",
    )
    parser.add_argument(
        "-v",
        "--version",
        default="latest",
        help=(
            "UniDic version or alias (default: 'latest', which resolves to "
            f"'{DEFAULT_UNIDIC_VERSION}'). Examples: 'latest', 'latest-full', "
            "'cwj-202512-full', 'csj-202512', 'cwj-2.3.0+2020-10-08', 'blank'."
        ),
    )
    parser.add_argument(
        "--corpus",
        choices=("cwj", "csj"),
        default=None,
        help="Corpus to select ('cwj' for written Japanese, 'csj' for spoken Japanese).",
    )
    parser.add_argument(
        "--edition",
        choices=("lite", "full"),
        default=None,
        help="Dictionary edition ('lite' for runtime files, 'full' including source CSVs).",
    )
    parser.add_argument(
        "-d",
        "--dest",
        default=None,
        help="Destination directory (defaults to the dicdir of the installed 'unidic' package).",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Re-download and overwrite even if the requested version is already installed.",
    )
    parser.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List all available UniDic versions and exit.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress and status output.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Per-request read timeout in seconds (default: 60).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Maximum number of download attempts (default: 3).",
    )
    return parser


def download_unidic_cli(argv: Sequence[str] | None = None) -> None:
    """CLI entry point for ``fugashi-download-unidic``."""
    parser = _build_download_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.list:
        releases = list_unidic_versions(corpus=args.corpus, edition=args.edition)
        print("Available UniDic versions:")
        for release in releases:
            marker = " (default)" if release.version == DEFAULT_UNIDIC_VERSION else ""
            print(f"  {release.version:<22} {release.label}{marker}")
            print(f"    {release.url}")
        return

    try:
        release = resolve_unidic_release(
            args.version,
            corpus=args.corpus,
            edition=args.edition,
        )
        target_dir = get_unidic_dir(args.dest)
        installed_before = None if args.force else get_installed_unidic_version(target_dir)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if not args.force and installed_before == release.version:
        if not args.quiet:
            print(f"UniDic {release.version} is already installed at {target_dir}")
        return

    if not args.quiet:
        print(f"Target:      {release.label} ({release.version})")
        print(f"URL:         {release.url}")
        print(f"Destination: {target_dir}")

    is_tty = sys.stderr.isatty()
    last_reported_pct = -1
    last_downloaded = 0

    def on_progress(downloaded: int, total: int | None) -> None:
        nonlocal last_reported_pct, last_downloaded
        if args.quiet:
            return
        if downloaded < last_downloaded:
            last_reported_pct = -1
        last_downloaded = downloaded
        if total and total > 0:
            pct = int(downloaded * 100 / total)
            if is_tty:
                sys.stderr.write(
                    f"\rDownloading: {_format_size(downloaded)} / {_format_size(total)} ({pct:3d}%)"
                )
                sys.stderr.flush()
            elif pct >= last_reported_pct + 10 or downloaded == total:
                last_reported_pct = pct
                sys.stderr.write(
                    f"Downloading: {_format_size(downloaded)} / {_format_size(total)} ({pct:3d}%)\n"
                )
                sys.stderr.flush()
        elif is_tty:
            sys.stderr.write(f"\rDownloading: {_format_size(downloaded)}")
            sys.stderr.flush()

    try:
        installed_dir = download_unidic(
            args.version,
            corpus=args.corpus,
            edition=args.edition,
            dest_dir=target_dir,
            force=args.force,
            timeout=args.timeout,
            retries=args.retries,
            progress_callback=on_progress if not args.quiet else None,
        )
    except Exception as exc:
        if is_tty and not args.quiet:
            sys.stderr.write("\n")
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if is_tty and not args.quiet:
        sys.stderr.write("\n")
    if not args.quiet:
        print(f"Installed UniDic {release.version} to {installed_dir}")
