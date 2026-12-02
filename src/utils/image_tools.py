from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import socket
from urllib.parse import urlparse

import aiohttp

try:
    from PIL import Image, ImageDraw, ImageFilter
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

logger = logging.getLogger("Kyro.Utils.ImageTools")


MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB cap


async def _is_public_url(url: str) -> bool:
    """Reject non-HTTP(S) schemes and URLs resolving to private/loopback/link-local IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "ip6-localhost") or host.endswith((".local", ".internal")):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
        return not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )
    except ValueError:
        pass
    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            ip_obj = ipaddress.ip_address(addr.split("%")[0])
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False
        return True
    except Exception:
        return False


async def download_image_bytes(
    url: str,
    session: aiohttp.ClientSession,
    max_size: int = MAX_IMAGE_BYTES,
) -> bytes | None:
    """
    Download image bytes safely from URL.
    Restricts to public http/https URLs and caps payload size to prevent OOM/SSRF.
    """
    if not isinstance(url, str) or not await _is_public_url(url):
        return None
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as resp:
            if resp.status != 200:
                return None
            content_length = resp.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > max_size:
                        return None
                except ValueError as v_err:
                    logger.debug(f"Content-Length parse notice: {v_err}")
            data = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > max_size:
                    return None
            return bytes(data)
    except Exception as dl_err:
        logger.debug(f"Image download notice: {dl_err}")
    return None


def create_slim_banner(
    image_bytes: bytes,
    target_width: int = 1000,
    target_height: int = 300,
    mode: str = "seamless",
) -> io.BytesIO:
    """
    Transform image into a seamless, edge-to-edge widescreen Discord header banner (1000x300px).
    - Ensures all text/graphics fit comfortably with safe vertical padding so NO letters/headers are cut.
    - Seamlessly extends the image's own matching background color across the full 1000px width.
    - 0% text cuts, 0% squishing, 0% dark frames.
    """
    if not HAS_PIL:
        return io.BytesIO(image_bytes)

    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    orig_w, orig_h = img.size

    # background: Stretch image to 1000x300 and apply a gentle blur so the exact background color/hue matches
    bg = img.resize((target_width, target_height), Image.Resampling.BILINEAR).convert("RGBA")
    bg = bg.filter(ImageFilter.GaussianBlur(radius=16))

    # crisp artwork: Scale to fit inside target_height with safe vertical padding (265px)
    safe_h = max(100, target_height - 30)
    scale = safe_h / orig_h
    new_w = int(orig_w * scale)
    new_h = int(orig_h * scale)

    if new_w > target_width - 32:
        scale = (target_width - 32) / orig_w
        new_w = int(orig_w * scale)
        new_h = int(orig_h * scale)

    crisp_art = img.resize((new_w, new_h), Image.Resampling.LANCZOS).convert("RGBA")

    # apply soft horizontal feathering to melt center card smoothly into background
    feather_w = min(40, new_w // 8)
    if feather_w > 5:
        mask = Image.new("L", (new_w, new_h), 255)
        m_draw = ImageDraw.Draw(mask)
        for x in range(feather_w):
            alpha = int(255 * (x / feather_w))
            m_draw.line([(x, 0), (x, new_h)], fill=alpha)
            m_draw.line([(new_w - 1 - x, 0), (new_w - 1 - x, new_h)], fill=alpha)
        crisp_art.putalpha(mask)

    # paste the crisp artwork in the center
    offset_x = (target_width - new_w) // 2
    offset_y = (target_height - new_h) // 2

    bg.paste(crisp_art, (offset_x, offset_y), crisp_art)

    output = io.BytesIO()
    bg.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output
