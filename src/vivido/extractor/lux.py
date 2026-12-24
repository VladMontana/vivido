import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from vivido.logger import logger


def lux_youtube_url(url: str) -> str | None:
    """Ограничивает резерв одиночными видео из поддерживаемых ботом ссылок."""
    try:
        parsed = urlparse(url if "://" in url else f"https://{url}")
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.hostname in ("youtu.be", "www.youtu.be"):
        pattern = r"/([\w-]{11})/?"
    elif parsed.hostname in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        pattern = r"/shorts/([\w-]{11})/?"
    else:
        return None

    match = re.fullmatch(pattern, parsed.path, flags=re.ASCII)
    if match:
        return f"https://www.youtube.com/watch?v={match[1]}"
    return None


def download_lux_video(
    url: str, directory: Path, max_height: int, max_bytes: int
) -> tuple[Path, str, bool] | None:
    """Извлекает сведения и скачивает один поток в выделенную директорию."""
    executable = shutil.which("lux")
    if not executable:
        logger.warning("Резерв Lux включён, но бинарник lux не найден")
        return None

    timeout_command = shutil.which("timeout") if os.name == "posix" else None

    def run(args: list[str], timeout: int) -> str:
        command = [executable, "--retry", "1", *args, url]
        if timeout_command:
            # В Linux ограничиваем также дочерний FFmpeg, запущенный Lux для склейки.
            command = [timeout_command, "--kill-after=1s", f"{timeout}s", *command]
        return subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 3 if timeout_command else timeout,
            check=True,
        ).stdout

    try:
        items = json.loads(run(["-j"], timeout=12))
        if (
            not isinstance(items, list)
            or len(items) != 1
            or not isinstance(items[0], dict)
            or items[0].get("type") != "video"
            or items[0].get("err")
        ):
            return None

        item = items[0]
        candidates = []
        for stream_id, stream in item["streams"].items():
            quality = stream.get("quality") or ""
            match = re.match(r"(\d+)p\s+video/(mp4|webm)\b", quality)
            size = stream.get("size")
            if (
                match
                and int(match[1]) <= max_height
                and isinstance(size, int)
                and 0 < size <= max_bytes
                and stream_id.isascii()
                and stream_id.isdecimal()
            ):
                candidates.append(
                    (int(match[1]), "avc1" in quality, stream_id, match[2], stream.get("parts") or [])
                )
        if not candidates:
            return None

        _, _, stream_id, extension, parts = max(candidates)
        run(["-s", "-f", stream_id, "-o", str(directory), "-O", "video"], timeout=35)
        path = directory / f"video.{extension}"
        if path.is_file() and 0 < path.stat().st_size <= max_bytes:
            return path, item.get("title") or "", len(parts) > 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        # Вывод Lux может содержать подписанные URL медиапотоков.
        logger.warning(f"Вызов Lux завершился ошибкой: {type(exc).__name__}")
    return None
