import logging
import sys
import threading
from django.core.files.storage import default_storage

logger = logging.getLogger(__name__)


_ALLOWED_PREFIXES = ("events/", "thumbnails/", "covers/", "watermarks/")


def _is_safe_storage_key(key: str) -> bool:
    if not key or not isinstance(key, str):
        return False
    clean = key.strip().lstrip("/")
    if not clean or clean.endswith("/") or ".." in clean:
        return False
    return clean.startswith(_ALLOWED_PREFIXES)


def collect_event_storage_keys(event) -> list[str]:
    """
    Stream all S3/disk keys for an event using iterator(chunk_size=1000)
    so 20,000+ images use minimal RAM. Deduplicates and validates every key.
    """
    keys = []
    seen = set()

    def _add(k):
        if _is_safe_storage_key(k) and k not in seen:
            seen.add(k)
            keys.append(k)

    if getattr(event, "thumbnail", None) and event.thumbnail.name:
        _add(event.thumbnail.name)
    if getattr(event, "watermark_image", None) and event.watermark_image.name:
        _add(event.watermark_image.name)

    for file_name, thumb_name in (
        event.images.values_list("file", "thumbnail").iterator(chunk_size=1000)
    ):
        _add(file_name)
        _add(thumb_name)
    return keys


def _delete_keys_sync(keys: list[str]):
    safe_keys = [k for k in dict.fromkeys(keys or []) if _is_safe_storage_key(k)]
    if not safe_keys:
        return

    # Check if default_storage is S3Boto3Storage (django-storages)
    is_s3 = hasattr(default_storage, "bucket_name") and hasattr(default_storage, "connection")
    if is_s3:
        try:
            s3_client = default_storage.connection.meta.client
            bucket_name = default_storage.bucket_name
            location = (getattr(default_storage, "location", "") or "").strip("/")

            for i in range(0, len(safe_keys), 1000):
                batch = safe_keys[i : i + 1000]
                objects = []
                for k in batch:
                    clean_k = k.lstrip("/")
                    full_k = f"{location}/{clean_k}" if location else clean_k
                    objects.append({"Key": full_k})
                if objects:
                    s3_client.delete_objects(
                        Bucket=bucket_name,
                        Delete={"Objects": objects, "Quiet": True},
                    )
            logger.info("[StorageCleanup] Batch-deleted %d S3 objects.", len(safe_keys))
            return
        except Exception as e:
            logger.warning("[StorageCleanup] S3 batch delete fallback: %s", e)

    # Local FileSystemStorage (or fallback)
    for k in safe_keys:
        try:
            if default_storage.exists(k):
                default_storage.delete(k)
        except Exception:
            pass


def delete_storage_keys_async(keys: list[str]):
    """
    Delete S3/disk keys in a lightweight daemon thread using 1,000-key S3 batches,
    keeping web requests (<200ms) and Celery AI workers 100% unblocked.
    """
    if not keys:
        return
    if "test" in sys.argv:
        _delete_keys_sync(keys)
        return
    t = threading.Thread(
        target=_delete_keys_sync,
        args=(keys,),
        daemon=True,
        name="Photona_Storage_BatchDelete",
    )
    t.start()
