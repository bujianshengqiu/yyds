"""Java标准页核对使用的独立转换脚本；只读固定临时文件，不读取项目.env或任何业务连接。"""

import hashlib
import json
import math
import sys
import warnings
from pathlib import Path

from PIL import Image, ImageOps


def render_page(source: Path, output: Path, media_type: str, page_no: int) -> dict:
    """参数: Java固定的输入/输出文件、已确认媒体类型、从1开始页码。返回: 标准页元数据。

    原图先检查完整大小；PDF先检查总页数。超限就拒绝，不能只渲染前几页假装处理完整。
    """
    # 1、限制本次解析的原件与页码；文件路径由Java配置与临时目录指定，模型和浏览器不能填。
    # 公共原页组件兼容既有20MiB材料；本日调查的更小5MiB范围在Java授权和AI清单层核验。
    if not source.is_file() or not 0 < source.stat().st_size <= 20 * 1024 * 1024:
        return {"errorCode": "MATERIAL_SOURCE_LIMIT"}
    if not 1 <= page_no <= 5:
        return {"errorCode": "MATERIAL_PAGE_INVALID"}
    Image.MAX_IMAGE_PIXELS = 20_000_000
    warnings.simplefilter("error", Image.DecompressionBombWarning)

    # 2、图片核真实格式、帧数和像素。按EXIF方向转正后缩到2560以内，不生成或补全文字。
    if media_type in {"image/png", "image/jpeg"}:
        with Image.open(source) as original:
            expected = "PNG" if media_type == "image/png" else "JPEG"
            if original.format != expected or getattr(original, "n_frames", 1) != 1 or page_no != 1:
                return {"errorCode": "MATERIAL_IMAGE_INVALID"}
            if original.width * original.height > 20_000_000:
                return {"errorCode": "MATERIAL_PIXEL_LIMIT"}
            orientation = original.getexif().get(274, 1)
            if orientation not in range(1, 9):
                return {"errorCode": "MATERIAL_ORIENTATION_INVALID"}
            with ImageOps.exif_transpose(original) as oriented:
                image = oriented.convert("RGB")
            image.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
            transform = {
                "kind": "EXIF_THUMBNAIL_V1",
                "orientation": orientation,
                "sourceWidth": original.width,
                "sourceHeight": original.height,
                "displayWidth": original.height if orientation in {5, 6, 7, 8} else original.width,
                "displayHeight": original.width if orientation in {5, 6, 7, 8} else original.height,
            }
        count = 1

    # 3、PDF必须未加密、总页数不超过5。目标页按144dpi渲染，像素封顶8百万，标注也保留。
    elif media_type == "application/pdf":
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw

        try:
            document = pdfium.PdfDocument(source)
        except pdfium.PdfiumError as error:
            return {
                "errorCode": "MATERIAL_PDF_ENCRYPTED"
                if error.err_code in {4, 5}
                else "MATERIAL_PARSE_FAILED"
            }
        with document:
            if raw.FPDF_GetSecurityHandlerRevision(document.raw) >= 0:
                return {"errorCode": "MATERIAL_PDF_ENCRYPTED"}
            count = len(document)
            if not 1 <= page_no <= count <= 5:
                return {"errorCode": "MATERIAL_PAGE_LIMIT"}
            page = document[page_no - 1]
            try:
                width, height = page.get_size()
                if not all(math.isfinite(value) and value > 0 for value in (width, height)):
                    return {"errorCode": "MATERIAL_PAGE_GEOMETRY_INVALID"}
                scale = min(2.0, math.sqrt(8_000_000 / (width * height)))
                while math.ceil(width * scale) * math.ceil(height * scale) > 8_000_000:
                    scale *= 0.999
                bitmap = page.render(scale=scale, draw_annots=True)
                try:
                    with bitmap.to_pil() as pixels:
                        image = pixels.convert("RGB")
                finally:
                    bitmap.close()
                transform = {
                    "kind": "PDFIUM_144DPI_CAPPED_V1",
                    "pdfPageNo": page_no,
                    "sourceWidthPoints": width,
                    "sourceHeightPoints": height,
                    "actualDpi": scale * 72,
                    "rotation": 0,
                }
            finally:
                page.close()
    else:
        return {"errorCode": "UNSUPPORTED_FOR_EXTRACTION"}

    # 4、从RGB像素重新写PNG，清除EXIF和附加文本。摘要绑定实际输出字节，而不是文件名。
    try:
        with Image.frombytes("RGB", image.size, image.tobytes()) as clean:
            clean.save(output, format="PNG", compress_level=6)
        payload = output.read_bytes()
        if len(payload) > 32 * 1024 * 1024:
            return {"errorCode": "MATERIAL_PAGE_TOO_LARGE"}
        return {
            "mediaType": media_type,
            "pageCount": count,
            "pageNo": page_no,
            "width": image.width,
            "height": image.height,
            "imageSize": len(payload),
            "imageSha256": hashlib.sha256(payload).hexdigest(),
            "transform": transform,
        }
    finally:
        image.close()


def main() -> None:
    """参数: Java受控驱动传入的四个命令行参数。返回: 无，只输出有限安全JSON，不输出原件或密钥。"""
    # Java/driver负责墙钟、内存、临时目录和进程回收；支持的平台再加CPU与文件大小硬限制。
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
        resource.setrlimit(resource.RLIMIT_FSIZE, (34 * 1024 * 1024, 34 * 1024 * 1024))
    try:
        result = render_page(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    except MemoryError:
        result = {"errorCode": "MATERIAL_MEMORY_LIMIT"}
    except Exception:
        # 子进程已无法提供业务结果；只交明确错误码，禁止把路径、原件文字或堆栈混入协议。
        result = {"errorCode": "MATERIAL_PARSE_FAILED"}
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
