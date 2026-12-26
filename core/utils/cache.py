import time
import uuid
from pathlib import Path

from core.constants.path import cache_path

CACHE_TTL_SECONDS = 86400


def random_cache_path(ftt: str = "") -> Path:
    """提供带有随机UUID文件名的缓存路径。"""
    if ftt:
        return cache_path / f"{str(uuid.uuid4())}.{ftt}"
    return cache_path / f"{str(uuid.uuid4())}"


def cleanup_cache(max_age: int = CACHE_TTL_SECONDS) -> int:
    """清理超过保留时间的缓存文件，返回清理数量。"""
    cutoff = time.time() - max_age
    removed = 0
    try:
        entries = list(cache_path.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_file() or entry.stat().st_mtime >= cutoff:
                continue
            entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


__all__ = ["CACHE_TTL_SECONDS", "cleanup_cache", "random_cache_path"]
