from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps
from pillow_heif import open_heif

HEIF_EXTENSIONS = frozenset({".heic", ".heif"})
PDF_EXTENSIONS = frozenset({".pdf"})
PDF_RENDER_DPI = 150
CONVERSION_FORMATS = {
    "JPG": {
        "extension": ".jpg",
        "pil_format": "JPEG",
        "save_kwargs": {"quality": 95, "subsampling": 0},
    },
    "PNG": {
        "extension": ".png",
        "pil_format": "PNG",
        "save_kwargs": {},
    },
    "WebP": {
        "extension": ".webp",
        "pil_format": "WEBP",
        "save_kwargs": {"quality": 95, "method": 6},
    },
}


@dataclass(frozen=True)
class ConversionTask:
    source: Path
    destination: Path
    page_index: int | None = None


def open_heif_image(path: Path) -> Image.Image:
    heif_file = open_heif(path, convert_hdr_to_8bit=True)
    return ImageOps.exif_transpose(heif_file.to_pillow())


def _open_pdf(path: Path):
    from PySide6.QtPdf import QPdfDocument

    document = QPdfDocument()
    document.load(str(path))
    if document.status() != QPdfDocument.Status.Ready or document.pageCount() < 1:
        document.close()
        raise ValueError(f"PDFを読み込めませんでした: {path.name}")
    return document


def _pdf_page_count(path: Path) -> int:
    document = _open_pdf(path)
    try:
        return document.pageCount()
    finally:
        document.close()


def plan_image_conversions(
    pairs: list[tuple[Path, Path]],
) -> list[ConversionTask]:
    tasks: list[ConversionTask] = []
    for source, destination in pairs:
        if source.suffix.casefold() not in PDF_EXTENSIONS:
            tasks.append(ConversionTask(source, destination))
            continue

        page_count = _pdf_page_count(source)
        if page_count == 1:
            tasks.append(ConversionTask(source, destination, 0))
            continue

        for page_index in range(page_count):
            page_destination = destination.with_name(
                f"{destination.stem}-{page_index + 1:03d}{destination.suffix}"
            )
            tasks.append(ConversionTask(source, page_destination, page_index))
    return tasks


def _render_pdf_page(document, page_index: int) -> Image.Image:
    from PySide6.QtCore import QBuffer, QIODevice, QSize

    point_size = document.pagePointSize(page_index)
    pixel_size = QSize(
        max(1, round(point_size.width() * PDF_RENDER_DPI / 72)),
        max(1, round(point_size.height() * PDF_RENDER_DPI / 72)),
    )
    rendered = document.render(page_index, pixel_size)
    if rendered.isNull():
        raise ValueError(f"PDFの{page_index + 1}ページを描画できませんでした")

    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise ValueError("PDF画像の一時バッファを開けませんでした")
    try:
        if not rendered.save(buffer, "PNG"):
            raise ValueError(f"PDFの{page_index + 1}ページを画像に変換できませんでした")
        data = bytes(buffer.data())
    finally:
        buffer.close()

    with Image.open(BytesIO(data)) as opened:
        return opened.copy()


def _prepare_image(image: Image.Image, output_format: str) -> Image.Image:
    if output_format == "JPG":
        if image.mode in {"RGBA", "LA"} or (
            image.mode == "P" and "transparency" in image.info
        ):
            image = image.convert("RGBA")
            background = Image.new("RGBA", image.size, "white")
            image = Image.alpha_composite(background, image).convert("RGB")
        elif image.mode != "RGB":
            image = image.convert("RGB")
    elif output_format == "PNG" and image.mode == "CMYK":
        image = image.convert("RGB")
    return image


def convert_images(
    pairs: list[tuple[Path, Path]] | list[ConversionTask],
    *,
    output_format: str,
    progress_cb: Callable[[int, int], None] | None = None,
) -> list[Path]:
    try:
        config = CONVERSION_FORMATS[output_format]
    except KeyError as error:
        raise ValueError(f"対応していない画像形式です: {output_format}") from error

    if pairs and isinstance(pairs[0], tuple):
        tasks = plan_image_conversions(pairs)
    else:
        tasks = pairs

    destinations: list[Path] = []
    pdf_documents: dict[Path, object] = {}
    total = len(tasks)
    try:
        for index, task in enumerate(tasks, start=1):
            source = task.source
            destination = task.destination
            if source.resolve() == destination.resolve():
                raise ValueError(f"保存先は元画像と別のパスにしてください: {source.name}")
            if destination.suffix.casefold() != config["extension"]:
                raise ValueError(f"{output_format}保存先ではありません: {destination.name}")

            if source.suffix.casefold() in PDF_EXTENSIONS:
                if task.page_index is None:
                    raise ValueError(f"PDFのページ番号が指定されていません: {source.name}")
                document = pdf_documents.get(source)
                if document is None:
                    document = _open_pdf(source)
                    pdf_documents[source] = document
                image = _render_pdf_page(document, task.page_index)
                exif = b""
            elif source.suffix.casefold() in HEIF_EXTENSIONS:
                image = open_heif_image(source)
                exif = image.getexif().tobytes()
            else:
                with Image.open(source) as opened:
                    image = ImageOps.exif_transpose(opened).copy()
                exif = image.getexif().tobytes()

            image = _prepare_image(image, output_format)
            temporary = destination.with_name(
                f".{destination.name}.{uuid.uuid4().hex}.tmp"
            )
            try:
                save_kwargs: dict[str, object] = {
                    "format": config["pil_format"],
                    **config["save_kwargs"],
                }
                if exif:
                    save_kwargs["exif"] = exif
                image.save(temporary, **save_kwargs)
                temporary.replace(destination)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise

            destinations.append(destination)
            if progress_cb is not None:
                progress_cb(index, total)
    finally:
        for document in pdf_documents.values():
            document.close()

    return destinations
