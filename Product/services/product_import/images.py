"""Image checks shared by the product importer and import_tryon_images."""
import io

from PIL import Image

# The storefront traces the lens tint mask from carousel_img[0]
# (UserSite src/lib/lensMask.ts): a studio shot on a near-white background,
# about 2:1 (the catalogue's photos are 1200x600).
FRONT_MIN_WIDTH = 800
FRONT_ASPECT = (1.6, 2.6)
FRONT_MIN_CORNER_LUMINANCE = 225
MIN_WIDTH = 1000


def image_has_alpha(im):
    """True when the image really uses transparency (not just an alpha band)."""
    im.load()
    if im.mode in ('RGBA', 'LA', 'PA'):
        return im.getextrema()[-1][0] < 255
    if im.mode == 'P' and 'transparency' in im.info:
        return True
    return False


def has_alpha(path_or_file):
    with Image.open(path_or_file) as im:
        return image_has_alpha(im)


def inspect(data: bytes):
    """Open image bytes. Returns (info dict, error message or None)."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            w, h = im.size
            info = {'width': w, 'height': h, 'format': im.format, 'alpha': image_has_alpha(im)}
            gray = im.convert('L')
            corners = [gray.getpixel((x, y)) for x, y in
                       ((1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2))] if w > 2 and h > 2 else [255]
            info['corner_luminance'] = min(corners)
            return info, None
    except Exception as exc:  # noqa: BLE001 - any undecodable file
        return None, f'图片打不开：{exc}'


def front_warnings(info):
    """Reasons the front photo may not work for the lens tint (may be empty)."""
    out = []
    w, h = info['width'], info['height']
    if w < FRONT_MIN_WIDTH:
        out.append(f'正面图太小（{w}×{h}，建议宽 ≥1200）')
    ratio = w / h if h else 0
    if not FRONT_ASPECT[0] <= ratio <= FRONT_ASPECT[1]:
        out.append(f'正面图比例 {ratio:.2f}，应约 2:1，镜片染色可能失败')
    if info['corner_luminance'] < FRONT_MIN_CORNER_LUMINANCE:
        out.append('正面图四角不是白底，镜片染色可能失败')
    return out
