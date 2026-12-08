# Simple File Compressor

A small file and folder compressor built with the Python standard library only.
It includes both a command-line interface and a local-only web interface. There
is nothing to install and no virtual environment required.

## Screenshots

![Upload screen](screenshots/upload-screen.png)

![Compression result](screenshots/result.png)

![Command line](screenshots/terminal.png)

## Requirements

- Python 3.8 or newer (tested with Python 3.14)
- No third-party packages

## Commands

```text
python compressor.py compress <input_path> [-o output_path]
python compressor.py decompress <input_path> [-o output_path]
```

Both commands accept `--algo {gzip,bz2,lzma,zip}` and `--force`.

- `gzip` is the default when compressing.
- When decompressing, the format is auto-detected from the archive header. Pass
  `--algo` to force a format.
- `--force` overwrites an existing output without asking. Without it, the tool
  asks for confirmation first.

## Default output names

| Input | Algorithm | Default output |
| --- | --- | --- |
| `file.txt` | `gzip` | `file.txt.gz` |
| `file.txt` | `bz2` | `file.txt.bz2` |
| `file.txt` | `lzma` | `file.txt.xz` |
| `file.txt` | `zip` | `file.txt.zip` |
| `folder` | `gzip` | `folder.tar.gz` |
| `folder` | `bz2` | `folder.tar.bz2` |
| `folder` | `lzma` | `folder.tar.xz` |
| `folder` | `zip` | `folder.tar.zip` |

Folders are bundled into a tar archive first, then compressed. On decompression,
a tar payload is restored as a folder; a normal payload is restored as a file.

## Examples

### Compress a file with the default algorithm

```text
python compressor.py compress notes.txt
```

Creates `notes.txt.gz` next to the input.

### Compress a file with each algorithm

```text
python compressor.py compress notes.txt --algo gzip
python compressor.py compress notes.txt --algo bz2
python compressor.py compress notes.txt --algo lzma
python compressor.py compress notes.txt --algo zip
```

`lzma` uses the `.xz` container (the standard format produced by Python's
`lzma` module).

### Compress a file to a chosen path

```text
python compressor.py compress notes.txt -o backups/notes-2026.gz
```

Parent folders are created automatically.

### Compress a folder

```text
python compressor.py compress my_folder
```

Creates `my_folder.tar.gz`.

```text
python compressor.py compress my_folder --algo bz2
python compressor.py compress my_folder --algo lzma
python compressor.py compress my_folder --algo zip
```

### Decompress

```text
python compressor.py decompress notes.txt.gz
python compressor.py decompress my_folder.tar.bz2
```

With automatic format detection, the matching `--algo` is optional.

To restore to a specific path:

```text
python compressor.py decompress notes.txt.xz -o restored-notes.txt
python compressor.py decompress my_folder.tar.gz -o restored_folder
```

For folder archives, `-o` names the restored folder. For single-file archives,
`-o` names the restored file.

### Already-compressed files

If compression saves less than 2%, the tool warns that the data may already be
compressed:

```text
Warning: this file seems to be already compressed. Saved only 0.1%.
Keep the compressed file anyway? (y/n)
```

For a single file, answering `n` discards the new archive and leaves the
original file unchanged. `--force` prints the warning but keeps the archive
without asking. Folder archives show the warning too but are always kept without
the question. Decompression never shows this prompt.

### Overwrite protection

If the output already exists, the tool asks before replacing it:

```text
python compressor.py compress notes.txt
```

Use `--force` to skip the overwrite prompt as well:

```text
python compressor.py compress notes.txt --force
```

### Help

```text
python compressor.py --help
python compressor.py compress --help
python compressor.py decompress --help
```

## Web interface

Start the local server:

```text
python server.py
```

It listens only on `http://127.0.0.1:8000` and opens the browser automatically.
Use `--no-browser` to start it without opening a browser, or choose another port:

```text
python server.py --no-browser
python server.py --port 8080
```

The web page supports:

- Drag-and-drop or file browsing for one file at a time.
- Compress and Decompress tabs.
- gzip, bz2, lzma, and zip selection for compression.
- Automatic format detection for decompression.
- Upload/processing progress, result statistics, and a download button.
- The already-compressed warning when savings are below 2%, while still offering
  the download.
- Friendly errors for empty files, corrupted or unsupported archives, and files
  larger than 200 MB.
- Temporary files that are removed after download or after 10 minutes.

The server uses raw request bodies with the filename in the `X-Filename` header.
It does not use the removed `cgi` module and does not accept multipart forms.

## Behavior and safety notes

- Compression prints the original size, compressed size, percentage of space
  saved, elapsed time, and whether integrity was verified.
- Large files (about 5 MB and above) show a simple text progress bar on stderr.
- After writing an archive, the tool decompresses it and compares a SHA-256
  digest with the original data before replacing the destination. ZIP CRC
  values are also validated while reading. A corrupt result is never installed
  over an existing file.
- Data is streamed in chunks, so large inputs are not loaded fully into memory.
- Output is written to a temporary file and moved into place only after
  verification succeeds.
- Empty input files are rejected with a friendly message.
- Errors such as missing files, permission problems, unsupported formats,
  corrupt archives, and unsafe tar paths are reported without a traceback.

## Run the tests

```text
python -m unittest -v test_compressor.py test_server.py
```

The CLI suite exercises round trips for text files, binary files, and folders
with all four algorithms. The server suite starts the web server on a free port
and tests HTTP round trips, filename sanitization, warnings, and error responses.
