"""Decode public list responses, including the API's compressed representation."""
import gzip
import sys


def utf8_output():
    """Keep redirected bilingual results and diagnostics readable on Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def read_text(response):
    raw = response.read()
    headers = getattr(response, "headers", None) or {}
    if raw and headers.get("Content-Encoding", "").strip().lower() == "gzip":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def emit(text, destination=None):
    """Leave stdout as default. Write exact UTF-8 only when requested, never overwrite."""
    if not destination:
        print(text)
        return
    try:
        with open(destination, "x", encoding="utf-8", newline="\n") as stream:
            stream.write(text + "\n")
    except FileExistsError:
        raise SystemExit(f"{destination} already exists. Use another --out path.") from None
    except OSError as exc:
        raise SystemExit(f"Cannot write {destination}: {exc}") from None
