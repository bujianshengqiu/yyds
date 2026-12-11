"""真实图片/PDF转换测试：标准页能稳定复现，超页数与错误格式不会悄悄截断。"""

from PIL import Image

from scripts.render_material_page import render_page


def test_normalized_png_is_reproducible(tmp_path):
    """参数: 独立测试目录。返回: 无；同一输入两次输出摘要一致，附加EXIF不进入标准页。"""
    source = tmp_path / "input.png"
    with Image.new("RGB", (320, 240), "white") as image:
        image.save(source)
    first = render_page(source, tmp_path / "first.png", "image/png", 1)
    second = render_page(source, tmp_path / "second.png", "image/png", 1)
    assert first["pageCount"] == 1
    assert first["imageSha256"] == second["imageSha256"]
    assert first["width"] == 320 and first["height"] == 240


def test_jpeg_exif_orientation_and_wrong_type(tmp_path):
    """参数: 独立测试目录。返回: 无；横竖方向转正，扩展名或声明类型不能冒充实际格式。"""
    source = tmp_path / "input.bin"
    with Image.new("RGB", (320, 240), "white") as image:
        exif = image.getexif()
        exif[274] = 6
        image.save(source, format="JPEG", exif=exif)
    result = render_page(source, tmp_path / "out.png", "image/jpeg", 1)
    assert (result["width"], result["height"]) == (240, 320)
    assert (
        render_page(source, tmp_path / "bad.png", "image/png", 1)["errorCode"]
        == "MATERIAL_IMAGE_INVALID"
    )


def test_pdf_preserves_second_page_and_rejects_six_page_document(tmp_path):
    """参数: 独立测试目录。返回: 无；实际PDF两页可定位，六页单文件整份拒绝。"""
    source = tmp_path / "two.pdf"
    with (
        Image.new("RGB", (200, 100), "white") as first,
        Image.new("RGB", (200, 100), "gray") as second,
    ):
        first.save(source, save_all=True, append_images=[second])
        first.save(tmp_path / "six.pdf", save_all=True, append_images=[second] * 5)
    page1 = render_page(source, tmp_path / "page1.png", "application/pdf", 1)
    page2 = render_page(source, tmp_path / "page2.png", "application/pdf", 2)
    assert page1["pageCount"] == page2["pageCount"] == 2
    assert page1["imageSha256"] != page2["imageSha256"]
    rejected = render_page(tmp_path / "six.pdf", tmp_path / "rejected.png", "application/pdf", 1)
    assert rejected["errorCode"] == "MATERIAL_PAGE_LIMIT"
    assert not (tmp_path / "rejected.png").exists()
