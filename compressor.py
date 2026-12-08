#!/usr/bin/env python3
"""A small, standard-library-only file/folder compressor.

Usage:
    python compressor.py compress <input_path> [-o output_path]
    python compressor.py decompress <input_path> [-o output_path]

Folders are bundled into an uncompressed tar archive first, then the tar
archive is compressed with the selected algorithm.
"""

import argparse
import bz2
import gzip
import hashlib
import hmac
import lzma
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib
from pathlib import Path, PurePosixPath


ALGORITHMS = ("gzip", "bz2", "lzma", "zip")
OUTPUT_EXTENSIONS = {
    "gzip": ".gz",
    "bz2": ".bz2",
    "lzma": ".xz",
    "zip": ".zip",
}
COMPRESSION_SUFFIXES = (".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz", ".zip")

READ_SIZE = 1024 * 1024
PROGRESS_THRESHOLD = 5 * 1024 * 1024  # Show a progress bar above ~5 MB.
LOW_SAVINGS_THRESHOLD = 2.0  # Percent; below this, warn about already-compressed data.


class CompressorError(Exception):
    """An expected, user-facing error."""


# ---------------------------------------------------------------------------
# Formatting and progress helpers
# ---------------------------------------------------------------------------


def human_size(size):
    """Return a compact human-readable size string."""
    size = float(max(0, int(size)))
    if size < 1024:
        return "{} B".format(int(size))
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024 or unit == "TB":
            return "{:.1f} {}".format(size, unit)
    return "{:.1f} TB".format(size)  # Unreachable, keeps analyzers happy.


def _savings_percent(original_size, compressed_size):
    """Return the percentage saved, avoiding a misleading negative zero."""
    if original_size <= 0:
        return 0.0
    saved = (1.0 - (compressed_size / original_size)) * 100.0
    if abs(saved) < 0.05:
        return 0.0
    return saved


class ProgressBar:
    """A tiny carriage-return progress bar that needs no dependencies."""

    def __init__(self, total, label, enabled=True):
        self.total = max(int(total), 1)
        self.label = label
        self.done = 0
        self.enabled = enabled and total >= PROGRESS_THRESHOLD
        self.width = 28
        self._last_percent = -1
        self._finished = False

    def _draw(self, percent):
        filled = int(self.width * percent / 100)
        bar = "#" * filled + "-" * (self.width - filled)
        shown_done = min(self.done, self.total)
        sys.stderr.write(
            "\r{} [{}] {:3d}% ({}/{})".format(
                self.label,
                bar,
                percent,
                human_size(shown_done),
                human_size(self.total),
            )
        )
        sys.stderr.flush()

    def update(self, amount):
        if amount <= 0:
            return
        self.done += amount
        if not self.enabled or self._finished:
            return
        percent = min(100, int(self.done * 100 / self.total))
        if percent != self._last_percent:
            self._last_percent = percent
            self._draw(percent)

    def finish(self):
        if not self.enabled or self._finished:
            return
        self._finished = True
        self.done = self.total
        if self._last_percent != 100:
            self._last_percent = 100
            self._draw(100)
        sys.stderr.write("\n")
        sys.stderr.flush()

    def cancel(self):
        if not self.enabled or self._finished:
            return
        self._finished = True
        sys.stderr.write("\n")
        sys.stderr.flush()


class ProgressReader:
    """Wrap a binary file and update a progress bar as bytes are read."""

    def __init__(self, fileobj, bar):
        self._fileobj = fileobj
        self._bar = bar

    def read(self, size=-1):
        data = self._fileobj.read(size)
        if data:
            self._bar.update(len(data))
        return data

    def readinto(self, buffer):
        number = self._fileobj.readinto(buffer)
        if number:
            self._bar.update(number)
        return number

    def __getattr__(self, name):
        # Delegate tell/seek/flush/etc. to the wrapped file object.
        return getattr(self._fileobj, name)


class HashingProgressReader(ProgressReader):
    """Progress reader that also computes a SHA-256 digest of the input."""

    def __init__(self, fileobj, bar):
        super().__init__(fileobj, bar)
        self._hasher = hashlib.sha256()

    def read(self, size=-1):
        data = super().read(size)
        if data:
            self._hasher.update(data)
        return data

    def readinto(self, buffer):
        number = super().readinto(buffer)
        if number:
            self._hasher.update(memoryview(buffer)[:number])
        return number

    def hexdigest(self):
        return self._hasher.hexdigest()


# ---------------------------------------------------------------------------
# Small path / archive helpers
# ---------------------------------------------------------------------------


def _resolved(path):
    """Resolve a path for comparisons, tolerating unusual filesystem paths."""
    try:
        return path.resolve()
    except OSError:
        return Path(os.path.abspath(str(path)))


def _is_within(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _same_path(first, second):
    return _resolved(first) == _resolved(second)


def _remove_path(path):
    """Remove a file, symlink, or directory tree."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _make_temp_file(destination):
    """Create an empty temporary file next to the final destination."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(
        prefix=".{}.".format(destination.name),
        suffix=".part",
        dir=str(destination.parent),
    )
    os.close(handle)
    return Path(name)


def _make_temp_tar():
    handle, name = tempfile.mkstemp(prefix="compressor-", suffix=".tar")
    os.close(handle)
    return Path(name)


def _safe_tar_path(destination, member_name):
    """Turn a tar member name into a path safely contained by destination."""
    normalized = member_name.replace("\\", "/") if os.name == "nt" else member_name
    pure = PurePosixPath(normalized)

    if pure.is_absolute() or ".." in pure.parts:
        raise CompressorError("Archive contains an unsafe path: {}".format(member_name))
    if os.name == "nt" and any(":" in part for part in pure.parts):
        raise CompressorError("Archive contains an unsafe path: {}".format(member_name))

    target = destination.joinpath(*pure.parts).resolve()
    if not _is_within(target, destination.resolve()):
        raise CompressorError("Archive contains an unsafe path: {}".format(member_name))
    return target


def _extract_tar_member(archive, member, destination):
    """Safely extract one tar member, rejecting paths outside destination."""
    target = _safe_tar_path(destination, member.name)

    if member.isdir():
        target.mkdir(parents=True, exist_ok=True)
        return

    target.parent.mkdir(parents=True, exist_ok=True)

    if member.isfile():
        source = archive.extractfile(member)
        if source is None:
            raise CompressorError("Could not read a file member from the tar archive.")
        with source, open(target, "wb") as output:
            shutil.copyfileobj(source, output, READ_SIZE)
        return

    if member.issym():
        link_name = member.linkname.replace("\\", "/") if os.name == "nt" else member.linkname
        pure_link = PurePosixPath(link_name)
        if pure_link.is_absolute() or (os.name == "nt" and any(":" in part for part in pure_link.parts)):
            raise CompressorError("Archive contains an unsafe symbolic link.")
        link_target = (target.parent / Path(*pure_link.parts)).resolve()
        if not _is_within(link_target, destination.resolve()):
            raise CompressorError("Archive contains a symbolic link outside the output folder.")
        if target.exists() or target.is_symlink():
            target.unlink()
        os.symlink(link_name, target, target_is_directory=link_target.is_dir())
        return

    if member.islnk():
        link_target = _safe_tar_path(destination, member.linkname)
        if not link_target.exists():
            raise CompressorError("Archive contains a hard link to a missing file.")
        os.link(link_target, target)
        return

    if member.ischr() or member.isblk() or member.isfifo():
        raise CompressorError("Archive contains a special file that cannot be extracted.")

    raise CompressorError("Archive contains an unsupported member type.")


def _create_tar(source_dir, tar_path):
    """Bundle a folder's contents (without an extra top-level folder)."""
    try:
        with tarfile.open(tar_path, "w", format=tarfile.PAX_FORMAT) as archive:
            archive.add(str(source_dir), arcname=".", recursive=True)
    except CompressorError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise CompressorError("Could not bundle the folder into a tar archive: {}".format(exc)) from exc


def _looks_like_tar(payload_path):
    try:
        return tarfile.is_tarfile(str(payload_path))
    except OSError as exc:
        raise CompressorError("Could not inspect the decompressed data: {}".format(exc)) from exc


def _extract_tar_payload(payload_path, target_dir):
    """Extract a tar payload into a new directory, replacing target only on success."""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary_dir = Path(
        tempfile.mkdtemp(prefix=".compressor-restore-", dir=str(target_dir.parent))
    )

    try:
        try:
            with tarfile.open(payload_path, "r") as archive:
                for member in archive:
                    _extract_tar_member(archive, member, temporary_dir)
        except CompressorError:
            raise
        except (OSError, tarfile.TarError) as exc:
            raise CompressorError("Could not extract the tar archive: {}".format(exc)) from exc

        if target_dir.exists() or target_dir.is_symlink():
            _remove_path(target_dir)
        os.replace(str(temporary_dir), str(target_dir))
        temporary_dir = None  # Success: the temporary directory now IS the target.
    finally:
        if temporary_dir is not None:
            shutil.rmtree(str(temporary_dir), ignore_errors=True)


def _install_file(payload_path, target_file):
    """Move a decompressed payload file into place."""
    if target_file.exists() and target_file.is_dir():
        raise CompressorError(
            "Output path is a directory, but the archive contains a single file."
        )
    target_file.parent.mkdir(parents=True, exist_ok=True)
    if target_file.exists() or target_file.is_symlink():
        target_file.unlink()
    shutil.move(str(payload_path), str(target_file))


# ---------------------------------------------------------------------------
# Compression / decompression streams
# ---------------------------------------------------------------------------


def _single_zip_member(archive):
    members = [item for item in archive.infolist() if not item.is_dir()]
    if not members:
        raise CompressorError("ZIP archive contains no files.")
    if len(members) > 1:
        raise CompressorError(
            "ZIP archive contains multiple files. This tool creates and supports "
            "single-file ZIP archives only."
        )
    return members[0]


def _compress_stream(
    source_path,
    destination_path,
    algorithm,
    source_size,
    member_name,
    show_progress=True,
):
    """Compress one file, returning the SHA-256 digest of the bytes read."""
    bar = ProgressBar(source_size, "Compressing", enabled=show_progress)
    reader = None

    try:
        with open(source_path, "rb") as source, open(destination_path, "wb") as destination:
            reader = HashingProgressReader(source, bar)

            if algorithm == "gzip":
                with gzip.GzipFile(
                    filename="", mode="wb", fileobj=destination, compresslevel=9, mtime=0
                ) as compressed:
                    shutil.copyfileobj(reader, compressed, READ_SIZE)

            elif algorithm == "bz2":
                with bz2.BZ2File(destination, "wb", compresslevel=9) as compressed:
                    shutil.copyfileobj(reader, compressed, READ_SIZE)

            elif algorithm == "lzma":
                with lzma.LZMAFile(
                    destination,
                    "wb",
                    format=lzma.FORMAT_XZ,
                    preset=6,
                ) as compressed:
                    shutil.copyfileobj(reader, compressed, READ_SIZE)

            elif algorithm == "zip":
                with zipfile.ZipFile(destination, "w", allowZip64=True) as archive:
                    info = zipfile.ZipInfo(member_name)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.date_time = (1980, 1, 1, 0, 0, 0)
                    info.external_attr = (0o600 & 0xFFFF) << 16
                    with archive.open(info, "w", force_zip64=True) as compressed:
                        shutil.copyfileobj(reader, compressed, READ_SIZE)

            else:
                raise CompressorError("Unsupported compression algorithm: {}".format(algorithm))

    except CompressorError:
        bar.cancel()
        raise
    except PermissionError:
        bar.cancel()
        raise
    except (OSError, EOFError, zipfile.BadZipFile, zlib.error, lzma.LZMAError) as exc:
        bar.cancel()
        raise CompressorError("Compression failed: {}".format(exc)) from exc

    bar.finish()
    return reader.hexdigest()


def _decompress_stream(archive_path, destination_path, algorithm, show_progress=True):
    """Decompress a single archive stream to destination_path."""
    bar = ProgressBar(archive_path.stat().st_size, "Decompressing", enabled=show_progress)

    try:
        with open(archive_path, "rb") as source, open(destination_path, "wb") as destination:
            reader = ProgressReader(source, bar)

            if algorithm == "gzip":
                with gzip.GzipFile(fileobj=reader, mode="rb") as decompressed:
                    shutil.copyfileobj(decompressed, destination, READ_SIZE)

            elif algorithm == "bz2":
                with bz2.BZ2File(reader, "rb") as decompressed:
                    shutil.copyfileobj(decompressed, destination, READ_SIZE)

            elif algorithm == "lzma":
                with lzma.LZMAFile(reader, "rb") as decompressed:
                    shutil.copyfileobj(decompressed, destination, READ_SIZE)

            elif algorithm == "zip":
                with zipfile.ZipFile(reader, "r") as archive:
                    info = _single_zip_member(archive)
                    with archive.open(info, "r") as decompressed:
                        shutil.copyfileobj(decompressed, destination, READ_SIZE)

            else:
                raise CompressorError("Unsupported compression algorithm: {}".format(algorithm))

    except CompressorError:
        bar.cancel()
        raise
    except PermissionError:
        bar.cancel()
        raise
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        lzma.LZMAError,
        zlib.error,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        bar.cancel()
        raise CompressorError(
            "Could not decompress '{}'. The file may be corrupt or not a valid "
            "{} archive: {}".format(archive_path, algorithm, exc)
        ) from exc

    bar.finish()


def _hash_stream(stream, hasher):
    while True:
        chunk = stream.read(READ_SIZE)
        if not chunk:
            break
        hasher.update(chunk)


def _decompressed_digest(archive_path, algorithm):
    """Compute SHA-256 of the decompressed payload (also validates ZIP CRCs)."""
    hasher = hashlib.sha256()

    try:
        with open(archive_path, "rb") as source:
            if algorithm == "gzip":
                with gzip.GzipFile(fileobj=source, mode="rb") as decompressed:
                    _hash_stream(decompressed, hasher)

            elif algorithm == "bz2":
                with bz2.BZ2File(source, "rb") as decompressed:
                    _hash_stream(decompressed, hasher)

            elif algorithm == "lzma":
                with lzma.LZMAFile(source, "rb") as decompressed:
                    _hash_stream(decompressed, hasher)

            elif algorithm == "zip":
                with zipfile.ZipFile(source, "r") as archive:
                    info = _single_zip_member(archive)
                    with archive.open(info, "r") as decompressed:
                        _hash_stream(decompressed, hasher)

            else:
                raise CompressorError("Unsupported compression algorithm: {}".format(algorithm))

    except CompressorError:
        raise
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        lzma.LZMAError,
        zlib.error,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise CompressorError("Could not verify the archive: {}".format(exc)) from exc

    return hasher.hexdigest()


def _verify_archive(archive_path, algorithm, expected_digest):
    actual_digest = _decompressed_digest(archive_path, algorithm)
    if not hmac.compare_digest(actual_digest, expected_digest):
        raise CompressorError(
            "Integrity check failed: decompressed data does not match the original."
        )


# ---------------------------------------------------------------------------
# Input validation, naming, and overwrite handling
# ---------------------------------------------------------------------------


def _validate_input(input_path):
    if not input_path.exists():
        raise CompressorError("Input path does not exist: {}".format(input_path))
    if input_path.is_dir():
        return "directory"
    if input_path.is_file():
        return "file"
    raise CompressorError("Input path must be a regular file or a directory.")


def _directory_size(path):
    total = 0

    def on_error(error):
        raise CompressorError("Could not read the input folder: {}".format(error))

    for root, _directories, files in os.walk(str(path), onerror=on_error, followlinks=False):
        for name in files:
            full_path = Path(root) / name
            try:
                info = full_path.lstat()
            except OSError as exc:
                raise CompressorError(
                    "Could not inspect '{}': {}".format(full_path, exc)
                ) from exc
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _default_compress_output(input_path, kind, algorithm):
    extension = OUTPUT_EXTENSIONS[algorithm]
    if kind == "directory":
        name = input_path.name
        if not name:
            raise CompressorError("Cannot compress a filesystem root.")
        return input_path.parent / "{}.tar{}".format(name, extension)
    return input_path.with_name(input_path.name + extension)


def _default_decompress_target(input_path, is_tar):
    name = input_path.name
    lower_name = name.lower()
    stem = None

    for suffix in sorted(COMPRESSION_SUFFIXES, key=len, reverse=True):
        if lower_name.endswith(suffix):
            stem = name[: -len(suffix)]
            break

    if not stem:
        stem = name + ".out"

    if is_tar and stem.lower().endswith(".tar"):
        stem = stem[:-4]

    if not stem or stem in (".", ".."):
        stem = name + ".out"

    return input_path.parent / stem


def _confirm_overwrite(path, force):
    """Prompt before replacing an existing path unless --force was supplied."""
    if not path.exists() and not path.is_symlink():
        return
    if force:
        return

    try:
        answer = input("'{}' already exists. Overwrite? [y/N] ".format(path)).strip().lower()
    except EOFError:
        raise CompressorError(
            "Cannot ask for overwrite confirmation because input is not interactive. "
            "Re-run with --force to overwrite."
        )

    if answer not in ("y", "yes"):
        raise CompressorError("Operation cancelled; the existing path was left unchanged.")


def _ask_keep_low_savings():
    """Ask whether to keep a file that barely compressed."""
    try:
        answer = input("Keep the compressed file anyway? (y/n) ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _detect_algorithm(archive_path):
    with open(archive_path, "rb") as handle:
        header = handle.read(8)

    if header.startswith(b"\x1f\x8b"):
        return "gzip"
    if header.startswith(b"BZh"):
        return "bz2"
    if header.startswith(b"\xfd7zXZ\x00"):
        return "lzma"
    if header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"

    raise CompressorError(
        "Unsupported or unrecognized archive format. Re-run with "
        "--algo gzip, --algo bz2, --algo lzma, or --algo zip."
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _command_compress(args):
    input_path = Path(args.input_path).expanduser()
    kind = _validate_input(input_path)

    if kind == "file":
        original_size = input_path.stat().st_size
        if original_size == 0:
            raise CompressorError("The input file is empty. Nothing to compress.")
    else:
        original_size = _directory_size(input_path)

    if args.output_path:
        output_path = Path(args.output_path).expanduser()
    else:
        output_path = _default_compress_output(input_path, kind, args.algo)

    if output_path.exists() and output_path.is_dir():
        raise CompressorError(
            "Output path is a directory; please provide a path for the compressed file."
        )
    if _same_path(input_path, output_path):
        raise CompressorError("Output path must be different from the input path.")

    if kind == "directory" and _is_within(_resolved(output_path), _resolved(input_path)):
        raise CompressorError("The output file cannot be inside the folder being compressed.")

    _confirm_overwrite(output_path, args.force)

    temporary_tar = None
    temporary_output = None
    started = time.perf_counter()

    try:
        if kind == "directory":
            sys.stderr.write("Bundling folder into a tar archive...\n")
            sys.stderr.flush()
            temporary_tar = _make_temp_tar()
            _create_tar(input_path, temporary_tar)
            source_for_compression = temporary_tar
            source_size = temporary_tar.stat().st_size
            member_name = "{}.tar".format(input_path.name)
        else:
            source_for_compression = input_path
            source_size = original_size
            member_name = input_path.name

        temporary_output = _make_temp_file(output_path)
        expected_digest = _compress_stream(
            source_for_compression,
            temporary_output,
            args.algo,
            source_size,
            member_name,
        )
        _verify_archive(temporary_output, args.algo, expected_digest)

        compressed_size = temporary_output.stat().st_size
        saved_percent = _savings_percent(original_size, compressed_size)

        # Always warn about negligible savings. Only single-file compression
        # asks whether to keep the result; folders are warned but kept, and
        # --force skips the question while keeping the output.
        if saved_percent < LOW_SAVINGS_THRESHOLD:
            print(
                "Warning: this file seems to be already compressed. "
                "Saved only {:.1f}%.".format(saved_percent)
            )
            if kind == "file" and not args.force and not _ask_keep_low_savings():
                print("Skipped. Original file left unchanged.")
                return 0

        os.replace(str(temporary_output), str(output_path))
        temporary_output = None
        elapsed = time.perf_counter() - started

    finally:
        if temporary_output is not None:
            try:
                temporary_output.unlink()
            except OSError:
                pass
        if temporary_tar is not None:
            try:
                temporary_tar.unlink()
            except OSError:
                pass

    print("Compressed '{}' -> '{}'".format(input_path, output_path))
    print("Original size:   {}".format(human_size(original_size)))
    print("Compressed size: {}".format(human_size(compressed_size)))
    print("Space saved:     {:.1f}%".format(saved_percent))
    print("Time taken:      {:.2f} seconds".format(elapsed))
    print("Integrity:       verified")
    return 0


def _command_decompress(args):
    input_path = Path(args.input_path).expanduser()
    kind = _validate_input(input_path)

    if kind != "file":
        raise CompressorError("Decompression input must be an archive file, not a directory.")
    if input_path.stat().st_size == 0:
        raise CompressorError("The archive file is empty.")

    algorithm = args.algo if args.algo else _detect_algorithm(input_path)
    started = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="compressor-") as temporary_directory:
        payload_path = Path(temporary_directory) / "payload"
        _decompress_stream(input_path, payload_path, algorithm)

        is_tar = _looks_like_tar(payload_path)

        if args.output_path:
            target_path = Path(args.output_path).expanduser()
        else:
            target_path = _default_decompress_target(input_path, is_tar)

        if _same_path(input_path, target_path):
            raise CompressorError("Output path must be different from the input archive.")
        if not is_tar and target_path.exists() and target_path.is_dir():
            raise CompressorError(
                "Output path is a directory, but the archive contains a single file."
            )

        _confirm_overwrite(target_path, args.force)

        if is_tar:
            _extract_tar_payload(payload_path, target_path)
        else:
            _install_file(payload_path, target_path)

    elapsed = time.perf_counter() - started
    print("Decompressed '{}' -> '{}'".format(input_path, target_path))
    print("Output type:     {}".format("folder" if is_tar else "file"))
    print("Time taken:      {:.2f} seconds".format(elapsed))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="compressor.py",
        description=(
            "Compress or decompress a single file or an entire folder using only "
            "the Python standard library."
        ),
        epilog=(
            "examples:\n"
            "  python compressor.py compress notes.txt\n"
            "  python compressor.py compress notes.txt -o backup.txt.gz --algo gzip\n"
            "  python compressor.py compress photos --algo bz2\n"
            "  python compressor.py compress project --algo zip --force\n"
            "  python compressor.py decompress notes.txt.gz\n"
            "  python compressor.py decompress project.tar.bz2 -o project_restored\n"
            "\n"
            "Folders are bundled into a tar archive first. gzip is the default for "
            "compression; decompression auto-detects the format."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version="%(prog)s 1.0",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="{compress,decompress}")
    subparsers.required = True

    compress_parser = subparsers.add_parser(
        "compress",
        help="compress a file or folder",
        description=(
            "Compress a file or a folder. A folder is bundled into a tar archive "
            "before compression."
        ),
        epilog=(
            "examples:\n"
            "  python compressor.py compress report.txt\n"
            "  python compressor.py compress report.txt --algo lzma\n"
            "  python compressor.py compress report.txt -o report.backup.gz --force\n"
            "  python compressor.py compress my_folder --algo bz2\n"
            "  python compressor.py compress my_folder -o backup.tar.zip --algo zip"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    compress_parser.add_argument("input_path", help="file or folder to compress")
    compress_parser.add_argument(
        "-o",
        "--output",
        dest="output_path",
        metavar="PATH",
        help="output archive path (required for a non-default name)",
    )
    compress_parser.add_argument(
        "--algo",
        choices=ALGORITHMS,
        default="gzip",
        help="compression algorithm (default: gzip)",
    )
    compress_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite existing output and keep low-savings results without asking",
    )

    decompress_parser = subparsers.add_parser(
        "decompress",
        help="restore a file or folder from an archive",
        description=(
            "Decompress an archive created by this tool. Tar payloads are restored "
            "as folders; other payloads are restored as files."
        ),
        epilog=(
            "examples:\n"
            "  python compressor.py decompress report.txt.gz\n"
            "  python compressor.py decompress report.txt.bz2 -o report.txt\n"
            "  python compressor.py decompress project.tar.xz -o project_restored\n"
            "  python compressor.py decompress project.tar.zip --force"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    decompress_parser.add_argument("input_path", help="archive to decompress")
    decompress_parser.add_argument(
        "-o",
        "--output",
        dest="output_path",
        metavar="PATH",
        help="restored file or folder path (default: derived from the archive name)",
    )
    decompress_parser.add_argument(
        "--algo",
        choices=ALGORITHMS,
        default=None,
        help="archive format; auto-detected from the file header by default",
    )
    decompress_parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing output without asking",
    )

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "compress":
            return _command_compress(args)
        return _command_decompress(args)

    except CompressorError as exc:
        print("Error: {}".format(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except PermissionError as exc:
        target = exc.filename or "the requested path"
        print("Error: Permission denied for {}.".format(target), file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        target = exc.filename or "the requested path"
        print("Error: File not found: {}".format(target), file=sys.stderr)
        return 1
    except OSError as exc:
        print("Error: {}".format(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # Last resort: never show a traceback to the user.
        print("Error: Unexpected failure: {}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
