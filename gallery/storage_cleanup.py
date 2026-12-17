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


def fast_delete_gallery_images(image_ids: list[int]):
    """
    Delete GalleryImage rows and their 3 FK/M2M children in 2,000-ID chunks using
    _raw_delete so 20,000+ deletes finish in <0.3s instead of firing 20,000
    synchronous post_delete os.listdir() signals inside the HTTP request.
    """
    if not image_ids:
        return
    from .models import FaceEmbedding, GalleryImage, PersonalGalleryLink, PhotoInteraction

    m2m_through = PersonalGalleryLink.images.through
    for i in range(0, len(image_ids), 2000):
        chunk = image_ids[i : i + 2000]
        FaceEmbedding.objects.filter(image_id__in=chunk)._raw_delete("default")
        m2m_through.objects.filter(galleryimage_id__in=chunk)._raw_delete("default")
        PhotoInteraction.objects.filter(image_id__in=chunk)._raw_delete("default")
        GalleryImage.objects.filter(id__in=chunk)._raw_delete("default")


def purge_renders_async(image_ids: list[int]):
    if not image_ids:
        return
    from .media_cache import purge_rendered_for_image

    def _run():
        for img_id in image_ids:
            try:
                purge_rendered_for_image(img_id)
            except Exception:
                pass

    if "test" in sys.argv:
        _run()
        return
    t = threading.Thread(target=_run, daemon=False, name="Photona_RenderCache_Purge")
    t.start()


def recalculate_user_storage_async(user_id: int):
    """
    Recalculate a user's used storage in a background thread so delete
    endpoints return immediately instead of blocking on storage calls.
    """
    if not user_id:
        return

    def _run():
        from django.contrib.auth.models import User
        from django.db import close_old_connections

        close_old_connections()
        try:
            user = User.objects.filter(pk=user_id).select_related("profile").first()
            if user:
                from .views import recalculate_user_storage

                recalculate_user_storage(user)
        except Exception:
            logger.exception(
                "[StorageCleanup] Storage recalculation failed for user %s", user_id
            )
        finally:
            close_old_connections()

    if "test" in sys.argv:
        _run()
        return
    t = threading.Thread(
        target=_run, daemon=True, name="Photona_StorageRecalc"
    )
    t.start()


def _recalculate_users_sync(user_ids: list[int]):
    if not user_ids:
        return
    from django.contrib.auth.models import User
    from django.db import close_old_connections

    close_old_connections()
    try:
        from .views import recalculate_user_storage

        for uid in dict.fromkeys(uid for uid in user_ids if uid):
            user = User.objects.filter(pk=uid).select_related("profile").first()
            if user:
                recalculate_user_storage(user)
    except Exception:
        logger.exception(
            "[StorageCleanup] Storage recalculation failed for users %s", user_ids
        )
    finally:
        close_old_connections()


def delete_storage_keys_async(keys: list[str], recalc_user_ids: list[int] = None):
    """
    Delete S3/disk keys in a background thread using 1,000-key S3 batches,
    then recalculate user storage in the same thread (no race condition),
    keeping web requests (<200ms) and Celery AI workers 100% unblocked.
    """
    user_ids = [uid for uid in (recalc_user_ids or []) if uid]
    if not keys and not user_ids:
        return

    def _run():
        if keys:
            _delete_keys_sync(keys)
        if user_ids:
            _recalculate_users_sync(user_ids)

    if "test" in sys.argv:
        _run()
        return
    t = threading.Thread(
        target=_run,
        daemon=False,
        name="Photona_Storage_BatchDelete",
    )
    t.start()
