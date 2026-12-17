import logging
import sys
import threading
from django.conf import settings
from django.core.files.storage import default_storage

logger = logging.getLogger(__name__)


def _is_safe_storage_key(key: str) -> bool:
    if not key or not isinstance(key, str):
        return False
    clean = key.strip().lstrip("/")
    if not clean or clean.endswith("/") or ".." in clean or "/" not in clean:
        return False
    return True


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

    for attr in ("cover_image", "thumbnail", "watermark_image"):
        field = getattr(event, attr, None)
        if field and getattr(field, "name", None):
            _add(field.name)

    for file_name, thumb_name in (
        event.images.values_list("file", "thumbnail").iterator(chunk_size=1000)
    ):
        _add(file_name)
        _add(thumb_name)
    return keys


def _delete_keys_sync(keys: list[str]):
    safe_keys = [k.strip().lstrip("/") for k in dict.fromkeys(keys or []) if _is_safe_storage_key(k)]
    if not safe_keys:
        return

    use_s3 = getattr(settings, "USE_S3", False) and getattr(settings, "AWS_STORAGE_BUCKET_NAME", None)
    if use_s3:
        try:
            import boto3

            s3_client = boto3.client(
                "s3",
                aws_access_key_id=getattr(settings, "AWS_ACCESS_KEY_ID", None),
                aws_secret_access_key=getattr(settings, "AWS_SECRET_ACCESS_KEY", None),
                region_name=getattr(settings, "AWS_S3_REGION_NAME", "us-east-1"),
            )
            bucket_name = settings.AWS_STORAGE_BUCKET_NAME
            location = (getattr(settings, "AWS_LOCATION", "") or "").strip("/")

            deleted_total = 0
            for i in range(0, len(safe_keys), 1000):
                batch = safe_keys[i : i + 1000]
                objects = [
                    {"Key": f"{location}/{k}" if location else k}
                    for k in batch
                ]
                resp = s3_client.delete_objects(
                    Bucket=bucket_name,
                    Delete={"Objects": objects, "Quiet": True},
                )
                errors = resp.get("Errors") or []
                if errors:
                    print(f"[StorageCleanup] S3 delete_objects errors: {errors[:5]}", flush=True)
                    logger.error("[StorageCleanup] S3 delete_objects errors: %s", errors[:5])
                deleted_total += len(batch) - len(errors)

            print(f"[StorageCleanup] Batch-deleted {deleted_total}/{len(safe_keys)} S3 objects.", flush=True)
            logger.info("[StorageCleanup] Batch-deleted %d/%d S3 objects.", deleted_total, len(safe_keys))
            return
        except Exception as e:
            print(f"[StorageCleanup] S3 batch delete failed: {e}", flush=True)
            logger.exception("[StorageCleanup] S3 batch delete failed: %s", e)

    # Local FileSystemStorage (or fallback)
    for k in safe_keys:
        try:
            if default_storage.exists(k):
                default_storage.delete(k)
        except Exception:
            pass


def delete_storage_keys_async(keys: list[str]):
    """
    Delete S3/disk keys in a background thread using 1,000-key S3 batches,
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
        daemon=False,
        name="Photona_Storage_BatchDelete",
    )
    t.start()
