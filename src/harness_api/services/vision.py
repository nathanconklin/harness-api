"""Only normalized image bytes from this request can cross the controller boundary."""

import base64
import io
import re
import warnings

from ..common import Fault, digest, require
from .files import local, read_file


def normalized(data, limits):
    from PIL import Image

    require(0 < len(data) <= limits.max_image, 413, "image_size", "Input image too large.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
                require(
                    image.width * image.height <= limits.max_pixels
                    and not getattr(image, "is_animated", False),
                    400,
                    "invalid_image",
                    "Use one still image within the pixel limit.",
                )
                image.thumbnail((2048, 2048))
                clean = image.convert("RGB")
                clean.info.clear()
                out = io.BytesIO()
                clean.save(out, format="PNG")
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise Fault(400, "invalid_image", "Invalid PNG, JPEG or WebP image.") from None
    require(
        out.tell() <= min(limits.max_image, 12 * 1024 * 1024),
        413,
        "image_size",
        "Normalized image exceeds limit.",
    )
    return out.getvalue()


def prepare_images(files, who, items):
    if not items:
        return {}
    who.need("files:read", "files:write")
    require(len(items) <= 4, 400, "too_many_images", "At most four images per request.")
    images = {}
    for item in items:
        src = item.get("image_url")
        if isinstance(src, dict):
            src = src.get("url")
        if src is not None:
            require(
                isinstance(src, str)
                and not item.get("file_id")
                and re.match(r"^data:image/(png|jpeg|webp);base64,", src),
                400,
                "invalid_image",
                "Use an image data URI or uploaded file ID. Remote URLs are disabled.",
            )
            try:
                data = base64.b64decode(src.split(",", 1)[1], validate=True)
            except ValueError:
                raise Fault(400, "invalid_image", "Malformed base64 image.") from None
        else:
            require(isinstance(item.get("file_id"), str), param="file_id")
            data = files.read(files.row(who.owner, item["file_id"]))
        png = normalized(data, files.limits)
        name = "uploads/input-" + digest(png)[:24] + ".png"
        if name in images:
            name = name[:-4] + f"-{len(images) + 1}.png"
        images[name] = png
    return images


def image_content(workspace, run, index, limits):
    require(type(index) is int and 1 <= index <= len(run["input_images"]))
    name = run["input_images"][index - 1]
    raw = read_file(local(workspace, name), limits.max_image)
    require(digest(raw) == run["image_hashes"][name], 409, "image_changed", "Reattach the original image.")
    return {"type": "image", "mimeType": "image/png", "data": base64.b64encode(raw).decode("ascii")}
