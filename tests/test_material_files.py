"""用 Pillow 真实生成图像和 PDF，再由正式 Pillow/PDFium 路径核验所有页面。"""

import hashlib
import io

import pytest
from PIL import Image

from app.errors import AppError
from app.materials.files import render_material


def material(raw, media="image/png", material_id="31"):
    """参数: 原件、媒体类型和编号。返回: 固定来源描述，原件改变时必须另算摘要。"""
    return {
        "materialId": material_id,
        "materialType": "NAMEPLATE",
        "mediaType": media,
        "sourceSize": len(raw),
        "sourceHash": hashlib.sha256(raw).hexdigest(),
    }


def image_bytes(color="red", *, size=(120, 80), mode="RGB", format="PNG", **options):
    """参数: 测试图像设置。返回: Pillow 真实编码的图片，避免仅测试伪造文件头。"""
    stream = io.BytesIO()
    with Image.new(mode, size, color) as image:
        image.save(stream, format=format, **options)
    return stream.getvalue()


def pdf_bytes(count):
    """参数: 页数。返回: Pillow 生成的完整多页 PDF，不引入新的 PDF 生成依赖。"""
    pages = [Image.new("RGB", (120 + i * 10, 80), (i * 30, 20, 80)) for i in range(count)]
    output = io.BytesIO()
    pages[0].save(output, "PDF", save_all=True, append_images=pages[1:])
    for page in pages:
        page.close()
    return output.getvalue()


def test_png_normalization_preserves_original_and_has_stable_identity():
    """参数: 无。返回: 原件不变，透明背景铺白，页摘要对应实际保存的 RGB PNG。"""
    raw = image_bytes((0, 0, 0, 0), mode="RGBA")
    descriptor = material(raw)
    before = raw[:]
    first, second = render_material(raw, descriptor), render_material(raw, descriptor)
    assert first == second and raw == before
    page = first[0]
    assert page["sourceHash"] == descriptor["sourceHash"]
    assert page["pageHash"] == hashlib.sha256(page["png"]).hexdigest()
    with Image.open(io.BytesIO(page["png"])) as image:
        assert image.mode == "RGB" and image.getpixel((0, 0)) == (255, 255, 255)
        assert not image.getexif()
    other = render_material(raw, material(raw, material_id="32"))[0]
    assert other["pageHash"] == page["pageHash"] and other["pageId"] != page["pageId"]


def test_jpeg_exif_is_applied_before_coordinates_are_created():
    """参数: 无。返回: 横图按 EXIF 转为竖图，后续模型坐标落在转正后的真实页图上。"""
    exif = Image.Exif()
    exif[274] = 6
    raw = image_bytes(format="JPEG", exif=exif)
    page = render_material(raw, material(raw, "image/jpeg"))[0]
    assert (page["width"], page["height"]) == (80, 120)


def test_large_but_allowed_image_is_resized_without_losing_page():
    """参数: 无。返回: 像素上限内的长图缩到最长 1600，仍保持对应原件摘要。"""
    raw = image_bytes(size=(2400, 1200))
    page = render_material(raw, material(raw))[0]
    assert (page["width"], page["height"]) == (1600, 800)


@pytest.mark.parametrize("pages", [1, 3, 6])
def test_pdfium_renders_every_page_with_separate_hash(pages):
    """参数: PDF 页数。返回: 全页真实渲染、页码连续、不同页不共用页标识。"""
    raw = pdf_bytes(pages)
    rendered = render_material(raw, material(raw, "application/pdf"))
    assert [page["pageNo"] for page in rendered] == list(range(1, pages + 1))
    assert len({page["pageId"] for page in rendered}) == pages
    assert len({page["pageHash"] for page in rendered}) == pages
    assert all(page["png"].startswith(b"\x89PNG") for page in rendered)


@pytest.mark.parametrize(
    "fault", ["hash", "size", "type", "header", "broken", "pixels", "pages", "empty"]
)
def test_bad_original_is_rejected_without_partial_success(fault):
    """参数: 原件故障类型。返回: 错摘要、格式、损坏、超限或空文件均明确失败。"""
    raw = image_bytes()
    desc = material(raw)
    if fault == "hash":
        desc["sourceHash"] = "0" * 64
    elif fault == "size":
        desc["sourceSize"] += 1
    elif fault == "type":
        desc["materialType"] = "INVOICE"
    elif fault == "header":
        desc["mediaType"] = "image/jpeg"
    elif fault == "broken":
        raw = raw[:35]
        desc = material(raw)
    elif fault == "pixels":
        raw = image_bytes(size=(3000, 2001))
        desc = material(raw)
    elif fault == "pages":
        raw = pdf_bytes(7)
        desc = material(raw, "application/pdf")
    else:
        raw = b""
        desc = material(raw)
    with pytest.raises(AppError):
        render_material(raw, desc)


def test_animation_is_not_silently_reduced_to_its_first_frame():
    """参数: 无。返回: 真实 APNG 的第二帧不能被忽略。"""
    output = io.BytesIO()
    with Image.new("RGB", (20, 20), "red") as first, Image.new("RGB", (20, 20), "blue") as second:
        first.save(output, "PNG", save_all=True, append_images=[second], duration=100)
    raw = output.getvalue()
    with pytest.raises(AppError) as error:
        render_material(raw, material(raw))
    assert error.value.code == "MULTIFRAME_UNSUPPORTED"


def test_encrypted_pdf_is_rejected_even_if_pdfium_could_open_it(monkeypatch):
    """参数: 替换 PDFium 加密检查结果。返回: 能打开但带安全处理器的 PDF 仍被明确拒绝。"""
    import pypdfium2.raw as pdfium_raw

    raw = pdf_bytes(1)
    monkeypatch.setattr(pdfium_raw, "FPDF_GetSecurityHandlerRevision", lambda doc: 2)
    with pytest.raises(AppError) as error:
        render_material(raw, material(raw, "application/pdf"))
    assert error.value.code == "ENCRYPTED_PDF_UNSUPPORTED"
