import io
import ipaddress
import uuid
from urllib.parse import urlparse

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import InMemoryUploadedFile
from PIL import Image, ImageOps

MAX_DIMENSION = 1920
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB

# Map PIL format names to MIME types
FORMAT_TO_MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "AVIF": "image/avif",
}

Image.MAX_IMAGE_PIXELS = 178956970  # ~13400x13400 pixels


def process_uploaded_image(image_file):
    """
    Validates, processes, and converts an uploaded image to AVIF format.

    Performs:
    1. File size validation
    2. Image integrity verification
    3. Format validation
    4. EXIF orientation correction
    5. Resize if exceeds MAX_DIMENSION
    6. Convert to AVIF for optimal compression

    Returns:
        tuple: (processed_file, width, height, content_type)

    Raises:
        ValidationError: If validation fails
    """
    if image_file.size > MAX_FILE_SIZE:
        raise ValidationError(
            f"File too large. Maximum size is {MAX_FILE_SIZE // (1024 * 1024)}MB, "
            f"got {image_file.size / (1024 * 1024):.1f}MB.",
            code="file_too_large",
        )

    try:
        img = Image.open(image_file)
        img.verify()
    except Exception as e:
        raise ValidationError(f"Invalid or corrupted image file: {e}")

    image_file.seek(0)
    img = Image.open(image_file)

    detected_format = img.format
    if detected_format not in FORMAT_TO_MIME:
        raise ValidationError(
            f"Unsupported image format '{detected_format}'. Allowed: JPEG, PNG, GIF, WEBP, AVIF.",
            code="unsupported_format",
        )

    is_animated = getattr(img, "is_animated", False) or (hasattr(img, "n_frames") and img.n_frames > 1)

    img = ImageOps.exif_transpose(img) or img

    width, height = img.size
    if not is_animated and (width > MAX_DIMENSION or height > MAX_DIMENSION):
        img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)
        width, height = img.size

    output = io.BytesIO()

    if is_animated:
        img_format = img.format or detected_format or "GIF"
        content_type = FORMAT_TO_MIME.get(img_format, "image/gif")
        # Derive the extension from the decoded format: storages pick the served
        # Content-Type from it, so a client-supplied name like "x.html" must not leak through.
        extension = f".{img_format.lower()}"

        if img_format == "GIF":
            img.save(output, format="GIF", save_all=True, optimize=True)
        else:
            img.save(output, format=img_format)
    else:
        content_type = "image/avif"
        extension = ".avif"

        if img.mode not in ("RGB", "RGBA"):
            if img.mode == "P" and "transparency" in img.info:
                img = img.convert("RGBA")
            elif img.mode in ("LA", "L"):
                img = img.convert("RGBA" if img.mode == "LA" else "RGB")
            else:
                img = img.convert("RGB")

        img.save(
            output,
            format="AVIF",
            quality=80,
            speed=8,
        )

    output.seek(0)
    output_size = output.getbuffer().nbytes

    new_filename = f"{uuid.uuid4()}{extension}"

    return (
        InMemoryUploadedFile(
            file=output,
            field_name="ImageField",
            name=new_filename,
            content_type=content_type,
            size=output_size,
            charset=None,
        ),
        width,
        height,
        content_type,
    )


def validate_image_source_url(url: str, allowed_hosts: list[str] | None = None) -> None:
    """
    Validate image-source URL syntax and the host allowlist (without network I/O).

    Uses an allowlist approach: the URL's host must be in the allowed set.
    Falls back to ALLOWED_IMAGE_SOURCE_HOSTS from Django settings.

    Raises ValidationError if the host is not allowed or the URL is malformed.
    Fetch only through download_image_source, which also validates DNS results
    and pins the connection to a public address to prevent DNS rebinding.
    """
    if allowed_hosts is None:
        from django.conf import settings

        allowed_hosts = getattr(settings, "ALLOWED_IMAGE_SOURCE_HOSTS", [])

    if not allowed_hosts:
        raise ValidationError("No allowed image source hosts are configured.")

    try:
        parsed = urlparse(url)
        parsed.port  # Validate malformed/out-of-range ports before opening a connection.
    except ValueError as exc:
        raise ValidationError("Image source URL is malformed.") from exc
    if parsed.username is not None or parsed.password is not None or any(ord(char) < 33 for char in url):
        raise ValidationError("Image source URL must not contain credentials or whitespace/control characters.")
    if parsed.scheme not in ("http", "https"):
        raise ValidationError(f"URL scheme '{parsed.scheme}' is not allowed. Only http and https are supported.")
    if not parsed.netloc:
        raise ValidationError("URL is missing a hostname.")
    hostname = (parsed.hostname or "").lower()
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValidationError(
                f"URL host '{hostname}' is a non-global IP address and is not allowed as an image source."
            )
    if hostname not in {h.lower() for h in allowed_hosts}:
        raise ValidationError(f"URL host '{parsed.hostname}' is not in the allowed image source hosts.")
