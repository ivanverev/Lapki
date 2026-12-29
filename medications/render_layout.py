"""Render one registry page in a separate process with a bounded output size."""

import sys
from math import isfinite

import pypdfium2 as pdf
from PIL import Image, ImageChops


def render(data, number):
    with pdf.PdfDocument(data) as document:
        if not 1 <= number <= min(3, len(document)):
            raise ValueError("Invalid page")
        page = document[number - 1]
        width, height = page.get_size()
        if not all(isfinite(x) and 1 <= x <= 100_000 for x in (width, height)):
            raise ValueError("Invalid page size")
        bitmap = page.render(scale=1150 / max(width, height))
        image = bitmap.to_pil().convert("RGB")
        bitmap.close()
        page.close()

    paper = Image.new("RGB", image.size, "white")
    ink = ImageChops.difference(image, paper).convert("L").point(lambda x: 255 if x > 37 else 0)
    box = ink.getbbox()
    if not box:
        raise ValueError("Blank page")
    x, y, right, bottom = box
    if min(right - x, bottom - y) < 30:
        raise ValueError("Empty label")
    return image.crop(
        (max(0, x - 6), max(0, y - 6), min(image.width, right + 6), min(image.height, bottom + 6))
    )


if __name__ == "__main__":
    render(sys.stdin.buffer.read(), int(sys.argv[1])).save(sys.stdout.buffer, "PNG")
