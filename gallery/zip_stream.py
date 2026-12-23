import os
import zipfile
from collections import deque
from django.http import StreamingHttpResponse


class _UnseekableZipBuffer:
    """
    File-like write buffer that reports seekable() == False so Python's stdlib
    zipfile.ZipFile writes streaming ZIP headers (data descriptors + ZIP64)
    without ever needing to seek backwards or hold the whole archive in RAM.
    """

    def __init__(self):
        self._chunks = deque()
        self._pos = 0

    def write(self, data):
        if data:
            self._chunks.append(bytes(data))
            self._pos += len(data)
        return len(data)

    def tell(self):
        return self._pos

    def flush(self):
        pass

    def seekable(self):
        return False

    def drain(self):
        while self._chunks:
            yield self._chunks.popleft()


def _dedupe_filename(filename, seen_names):
    """Ensure every file inside the ZIP has a unique archive path."""
    if filename not in seen_names:
        seen_names[filename] = 1
        return filename
    base, ext = os.path.splitext(filename)
    idx = seen_names[filename] + 1
    candidate = f"{base}_{idx}{ext}"
    while candidate in seen_names:
        idx += 1
        candidate = f"{base}_{idx}{ext}"
    seen_names[filename] = idx
    seen_names[candidate] = 1
    return candidate


def _zip_chunk_generator(entries_iter, read_chunk_size=262144):
    """
    Yields raw bytes of a valid ZIP archive on the fly.
    `entries_iter` yields tuples of `(archive_name, data_or_fileobj)`:
      - `bytes` / `bytearray` / `memoryview`: written directly to the ZIP entry.
      - file-like object with `.read(size)`: streamed in `read_chunk_size` chunks
        (default 256 KB) and closed automatically after reading.
    """
    buf = _UnseekableZipBuffer()
    seen_names = {}

    with zipfile.ZipFile(buf, mode='w', compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for archive_name, payload in entries_iter:
            if payload is None:
                continue
            unique_name = _dedupe_filename(archive_name, seen_names)
            try:
                if isinstance(payload, (bytes, bytearray, memoryview)):
                    if not payload:
                        continue
                    with zf.open(unique_name, mode='w', force_zip64=True) as entry:
                        mv = memoryview(payload)
                        for offset in range(0, len(mv), read_chunk_size):
                            entry.write(mv[offset:offset + read_chunk_size])
                            yield from buf.drain()
                elif hasattr(payload, 'read'):
                    try:
                        with zf.open(unique_name, mode='w', force_zip64=True) as entry:
                            while True:
                                chunk = payload.read(read_chunk_size)
                                if not chunk:
                                    break
                                entry.write(chunk)
                                yield from buf.drain()
                    finally:
                        try:
                            payload.close()
                        except Exception:
                            pass
            except Exception as err:
                print(f"[ZipStream] Skipping '{unique_name}': {err}")
            yield from buf.drain()

    # Flush central directory & EOCD written on zf.__exit__
    yield from buf.drain()


def build_streaming_zip_response(entries_iter, zip_filename):
    """
    Creates a StreamingHttpResponse for a ZIP download that starts sending bytes
    immediately (~0.2s TTFB), uses constant ~10-20 MB RAM regardless of archive size,
    and disables Nginx proxy buffering to prevent 504 Gateway Time-out errors.
    """
    response = StreamingHttpResponse(
        _zip_chunk_generator(entries_iter),
        content_type='application/zip',
    )
    response['Content-Disposition'] = f'attachment; filename="{zip_filename}"'
    response['X-Accel-Buffering'] = 'no'
    response['Cache-Control'] = 'no-cache'
    return response
