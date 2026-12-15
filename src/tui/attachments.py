"""Clipboard images and file references in terminal drafts."""

import base64
from io import BytesIO
from pathlib import Path
import re
from typing import Callable


def clipboard_image():
    try:
        from PIL import Image, ImageGrab
    except ImportError as error:
        raise ValueError("Pillow is required to paste clipboard images") from error
    image = ImageGrab.grabclipboard()
    if not isinstance(image, Image.Image):
        raise ValueError("The clipboard has no image")
    with image, BytesIO() as buffer:
        if image.width * image.height > 16_000_000:
            raise ValueError("Clipboard image exceeds 16 megapixels")
        image.save(buffer, format="PNG")
        if buffer.tell() > 2 * 1024 * 1024:
            raise ValueError("Image attachment exceeds 2 MiB")
        return {"mime": "image/png", "data": base64.b64encode(buffer.getvalue()).decode("ascii")}


def resolve_file_references(text: str, log_fn: Callable[[str, str], None] = None, *, images=None) -> str:
    """
    Parse @filename references in text and inject file contents.
    
    :param text: The input text potentially containing @filepath
    :param log_fn: Optional callback taking (filepath, message_or_error) for logging
    :return: Processed text with file contents injected
    """
    pattern = r'(?<![\w@])@(?:"([^"\r\n]+)"|([^\s`"<>|]+))'
    matches = re.finditer(pattern, text)
    result = text
    offset = 0
    for match in matches:
        file_path = match.group(1) or match.group(2)
        path = Path(file_path).expanduser()
        if path.is_file():
            try:
                mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}.get(path.suffix.lower())
                if mime and images is not None:
                    if len(images) >= 4:
                        raise ValueError("A prompt can include up to four images")
                    limit = 2 * 1024 * 1024
                    with path.open("rb") as stream:
                        payload = stream.read(limit + 1)
                    if len(payload) > limit:
                        raise ValueError("Image attachment exceeds 2 MiB")
                    images.append({"mime": mime, "data": base64.b64encode(payload).decode("ascii")})
                    injection = f" [Image attachment: {file_path}] "
                else:
                    with path.open("rb") as stream:
                        payload = stream.read(65537)
                    if len(payload) > 65536:
                        raise ValueError("Text attachment exceeds 64 KiB")
                    content = payload.decode("utf-8-sig")
                    injection = f"\n[File Context: {file_path}]\n```\n{content}\n```\n"
                if log_fn:
                    log_fn(file_path, f"Loaded context from: {file_path}")
                else:
                    print(f"Loaded context from: {file_path}")
                start = match.start() + offset
                end = match.end() + offset
                result = result[:start] + injection + result[end:]
                offset += len(injection) - (end - start)
            except Exception as e:
                err_msg = f"Failed to read {file_path}: {e}"
                if log_fn:
                    log_fn(file_path, err_msg)
                else:
                    print(err_msg)
    return result
