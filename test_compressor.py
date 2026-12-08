#!/usr/bin/env python3
"""Tests for compressor.py using the public command-line entry point."""

import io
import random
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import compressor


class CompressorTests(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory(prefix="compressor-tests-")
        self.root = Path(self._temporary_directory.name)

    def tearDown(self):
        self._temporary_directory.cleanup()

    def run_cli(self, *arguments):
        """Run compressor.main in-process and capture its output."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = compressor.main([str(argument) for argument in arguments])
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def compress(self, source, archive, algorithm):
        exit_code, stdout, stderr = self.run_cli(
            "compress", source, "--algo", algorithm, "-o", archive
        )
        self.assertEqual(
            exit_code,
            0,
            "compress failed for {}\nstdout:\n{}\nstderr:\n{}".format(
                algorithm, stdout, stderr
            ),
        )
        self.assertTrue(archive.is_file(), "archive was not created for {}".format(algorithm))

    def decompress(self, archive, target, algorithm):
        exit_code, stdout, stderr = self.run_cli(
            "decompress", archive, "-o", target
        )
        self.assertEqual(
            exit_code,
            0,
            "decompress failed for {}\nstdout:\n{}\nstderr:\n{}".format(
                algorithm, stdout, stderr
            ),
        )
        self.assertTrue(target.exists(), "restored path was not created for {}".format(algorithm))

    def test_text_file_round_trip(self):
        original = (
            "SqueezeIt round-trip test: café, 東京, emoji ✅, and repeated text.\n"
            * 2500
        ).encode("utf-8")
        source = self.root / "notes.txt"
        source.write_bytes(original)

        for algorithm in compressor.ALGORITHMS:
            with self.subTest(algorithm=algorithm):
                extension = compressor.OUTPUT_EXTENSIONS[algorithm]
                archive = self.root / "notes-{}{}".format(algorithm, extension)
                restored = self.root / "restored-notes-{}.txt".format(algorithm)

                self.compress(source, archive, algorithm)
                self.decompress(archive, restored, algorithm)

                self.assertEqual(restored.read_bytes(), original)

    def test_binary_file_round_trip(self):
        original = bytes(range(256)) * 1024
        source = self.root / "sample.bin"
        source.write_bytes(original)

        for algorithm in compressor.ALGORITHMS:
            with self.subTest(algorithm=algorithm):
                extension = compressor.OUTPUT_EXTENSIONS[algorithm]
                archive = self.root / "sample-{}{}".format(algorithm, extension)
                restored = self.root / "restored-sample-{}.bin".format(algorithm)

                self.compress(source, archive, algorithm)
                self.decompress(archive, restored, algorithm)

                self.assertEqual(restored.read_bytes(), original)

    def test_folder_round_trip(self):
        source = self.root / "sample folder"
        (source / "nested" / "deeper").mkdir(parents=True)
        (source / "empty-folder").mkdir()
        files = {
            "readme.md": b"# Sample folder\n\nRound-trip me.\n",
            "empty.txt": b"",
            "data.bin": bytes(range(256)) * 64,
            "nested/notes.txt": "Folder notes: café, 東京, ✅\n".encode("utf-8") * 200,
            "nested/deeper/config.json": b'{"algorithm": "all", "ok": true}\n',
        }
        for relative_name, data in files.items():
            destination = source / relative_name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)

        expected_files = dict(files)
        expected_directories = {"empty-folder", "nested", "nested/deeper"}

        for algorithm in compressor.ALGORITHMS:
            with self.subTest(algorithm=algorithm):
                extension = compressor.OUTPUT_EXTENSIONS[algorithm]
                archive = self.root / "folder-{}.tar{}".format(algorithm, extension)
                restored = self.root / "restored-folder-{}".format(algorithm)

                self.compress(source, archive, algorithm)
                self.decompress(archive, restored, algorithm)

                actual_files = {
                    path.relative_to(restored).as_posix(): path.read_bytes()
                    for path in restored.rglob("*")
                    if path.is_file()
                }
                actual_directories = {
                    path.relative_to(restored).as_posix()
                    for path in restored.rglob("*")
                    if path.is_dir()
                }

                self.assertEqual(actual_files, expected_files)
                self.assertEqual(actual_directories, expected_directories)

    def test_incompressible_file_triggers_low_savings_warning(self):
        original = random.Random(2026).randbytes(512 * 1024)
        source = self.root / "random.bin"
        source.write_bytes(original)
        archive = self.root / "random.bin.gz"

        exit_code, stdout, stderr = self.run_cli(
            "compress", source, "--algo", "gzip", "--force"
        )

        self.assertEqual(exit_code, 0, "stdout:\n{}\nstderr:\n{}".format(stdout, stderr))
        self.assertTrue(archive.is_file())
        self.assertIn("Warning: this file seems to be already compressed.", stdout)
        self.assertIn("Saved only", stdout)
        self.assertLess(
            compressor._savings_percent(len(original), archive.stat().st_size),
            compressor.LOW_SAVINGS_THRESHOLD,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
