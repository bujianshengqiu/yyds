"""把获准原件的全部页面规范化为 PNG；转换成功只表示可读文件，不代表人工复核通过。"""

import hashlib
import io
import math
from contextlib import closing
from uuid import NAMESPACE_URL, uuid5

from PIL import Image, ImageOps, UnidentifiedImageError

from app.errors import AppError

MAX_SOURCE_BYTES = 5 * 1024 * 1024
MAX_PAGES = 6
MAX_PIXELS = 6_000_000
MAX_EDGE = 1600


def render_material(raw, descriptor):
    """参数: 下载原件字节和服务端固定描述。返回: 全部页面及其原件摘要、页图摘要和 PNG 字节。"""
    # 1. 核对实际字节；不能拿替换后的图片沿用原资料编号，也不能相信扩展名。
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_SOURCE_BYTES:
        raise AppError("MATERIAL_SIZE_INVALID", "原件必须非空且不超过 5 MiB", 422)
    if len(raw) != descriptor.get("sourceSize") or (
        hashlib.sha256(raw).hexdigest() != descriptor.get("sourceHash")
    ):
        raise AppError("SOURCE_CHANGED", "原件大小或摘要与获准版本不符", 409)
    if not isinstance(descriptor.get("materialId"), str) or not descriptor["materialId"]:
        raise AppError("MATERIAL_SOURCE_INVALID", "原件缺少固定材料编号", 422)
    if descriptor.get("materialType") != "NAMEPLATE":
        raise AppError("MATERIAL_TYPE_UNSUPPORTED", "当前流程只处理药品外盒标签", 422)
    signatures = {
        "image/png": b"\x89PNG\r\n\x1a\n",
        "image/jpeg": b"\xff\xd8\xff",
        "application/pdf": b"%PDF-",
    }
    media = descriptor.get("mediaType")
    if media not in signatures or not raw.startswith(signatures[media]):
        raise AppError("MATERIAL_FORMAT_INVALID", "只接收内容与声明一致的 PNG、JPEG、PDF", 422)
    if media == "application/pdf":
        return render_pdf(raw, descriptor)
    # 2. 图片先检查帧数和原始尺寸，再完整解码。动画不能只取第一帧。
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if getattr(source, "n_frames", 1) != 1:
                raise AppError("MULTIFRAME_UNSUPPORTED", "多帧图片请拆成明确单页", 422)
            if source.width * source.height > MAX_PIXELS:
                raise AppError("PAGE_TOO_LARGE", "原始图片超过六百万像素", 422)
            source.load()
            upright = ImageOps.exif_transpose(source)
            try:
                return [make_page(upright, descriptor, 1)]
            finally:
                upright.close()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AppError("MATERIAL_UNREADABLE", "图片损坏或无法安全解码", 422) from exc


def render_pdf(raw, descriptor):
    """参数: 已核原件 PDF 字节及来源。返回: 每一页渲染结果；超页数或任一页失败时整份失败。"""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_raw

    # 先确定整份页数。六页以上不截断，也不在处理了前几页后开始调用视觉模型。
    try:
        document = pdfium.PdfDocument(raw)
    except pdfium.PdfiumError as exc:
        raise AppError("MATERIAL_UNREADABLE", "PDF 损坏或需要密码", 422) from exc
    try:
        if pdfium_raw.FPDF_GetSecurityHandlerRevision(document.raw) != -1:
            raise AppError("ENCRYPTED_PDF_UNSUPPORTED", "请提供未加密的 PDF", 422)
        if not 1 <= len(document) <= MAX_PAGES:
            raise AppError("MATERIAL_PAGE_LIMIT", "本次材料最多六页，不能截取部分页面", 422)
        pages = []
        for number in range(len(document)):
            with closing(document[number]) as page:
                width, height = page.get_size()
                if not all(math.isfinite(value) and value > 0 for value in (width, height)):
                    raise AppError("PAGE_SIZE_INVALID", "PDF 页面尺寸无效", 422)
                scale = min(150 / 72, MAX_EDGE / max(width, height))
                if math.ceil(width * scale) * math.ceil(height * scale) > MAX_PIXELS:
                    raise AppError("PAGE_TOO_LARGE", "PDF 渲染页超过像素上限", 422)
                # PDFium 负责实际渲染，坐标始终对应此处保存并送给模型的同一张页图。
                with closing(page.render(scale=scale)) as bitmap:
                    image = bitmap.to_pil()
                    try:
                        pages.append(make_page(image, descriptor, number + 1))
                    finally:
                        image.close()
        return pages
    except pdfium.PdfiumError as exc:
        raise AppError("MATERIAL_UNREADABLE", "PDF 某一页无法完整渲染", 422) from exc
    finally:
        document.close()


def make_page(image, descriptor, page_no):
    """参数: 已转正页图、固定来源和一开始的页码。返回: 统一白底 RGB PNG 与稳定页标识。"""
    # 只生成新的页图；原件保持原样，透明区域铺白，去掉原件的 EXIF 等附带信息。
    rgba = image.convert("RGBA")
    normalized = Image.new("RGB", rgba.size, "white")
    normalized.paste(rgba, mask=rgba.getchannel("A"))
    rgba.close()
    normalized.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    normalized.save(output, "PNG", optimize=False)
    png = output.getvalue()
    page_hash = hashlib.sha256(png).hexdigest()
    source = f"{descriptor['materialId']}:{descriptor['sourceHash']}:{page_no}:{page_hash}"
    result = {
        "pageId": str(uuid5(NAMESPACE_URL, source)),
        "materialId": descriptor["materialId"],
        "sourceHash": descriptor["sourceHash"],
        "pageHash": page_hash,
        "pageNo": page_no,
        "width": normalized.width,
        "height": normalized.height,
        "png": png,
    }
    normalized.close()
    return result
