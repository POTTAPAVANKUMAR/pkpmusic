import re

def upscale_thumbnail(url: str) -> str:
    if not url:
        return url
    
    # Google User Content URLs (replace with optimal high-res 544x544 or 800x800 square cover art)
    if "ggpht.com" in url or "googleusercontent.com" in url:
        return re.sub(r'=w\d+-h\d+[^\s]*', '=w544-h544-l90-rj', url)
    
    # YouTube standard thumbnails -> hqdefault (always available, unlike maxres/sd).
    # Match the whole filename: a substring check for "default.jpg" also matched
    # "hqdefault.jpg" and produced broken "hqhqdefault.jpg" URLs.
    if "i.ytimg.com" in url or "img.youtube.com" in url:
        return re.sub(r'/(?:default|mqdefault|sddefault)\.jpg', '/hqdefault.jpg', url)

    return url

def extract_thumbnail_url(item: dict) -> str:
    """Safely extract and upscale thumbnail url from any ytmusic dictionary."""
    if not item or not isinstance(item, dict):
        return None
    thumbs = item.get('thumbnails') or item.get('thumbnail')
    if thumbs and isinstance(thumbs, list) and len(thumbs) > 0:
        for t in reversed(thumbs):
            if isinstance(t, dict) and t.get('url'):
                return upscale_thumbnail(t['url'])
    elif isinstance(thumbs, str):
        return upscale_thumbnail(thumbs)
    return None


def shrink_data_url_image(data_url: str, max_side: int = 256, quality: int = 82) -> str:
    """Downscale a ``data:image/...;base64,`` avatar to a small JPEG data URL.

    Avatars are embedded in every friends/users list, so a raw phone photo (several MB)
    would bloat those responses. Non-data URLs and undecodable payloads are returned as-is.
    """
    if not data_url or not data_url.startswith("data:image"):
        return data_url
    try:
        import base64
        import io
        from PIL import Image, ImageOps

        header, _, b64 = data_url.partition(",")
        if ";base64" not in header:
            return data_url
        img = Image.open(io.BytesIO(base64.b64decode(b64)))
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.thumbnail((max_side, max_side))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return data_url
