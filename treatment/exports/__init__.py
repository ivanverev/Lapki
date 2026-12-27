from io import BytesIO

from django.http import FileResponse
from django.utils.cache import patch_cache_control

from .data import Tables
from .documents import docx_file, pdf_file
from .spreadsheets import csv_file, xlsx_file

OFFICE = "application/vnd.openxmlformats-officedocument."
FORMATS = {
    "pdf": (pdf_file, "application/pdf"),
    "docx": (docx_file, OFFICE + "wordprocessingml.document"),
    "xlsx": (xlsx_file, OFFICE + "spreadsheetml.sheet"),
    "csv": (csv_file, "text/csv; charset=utf-8"),
}


def download(pet, report, extension):
    render, mime = FORMATS[extension]
    data = Tables(pet, report)
    stream = BytesIO()
    render(data, stream)
    stream.seek(0)
    name = "".join(c if c.isalnum() or c in " -" else "_" for c in pet.name).strip()[:40]
    filename = f"Лапки_{name}_Отчёт_{report['start']}_{report['end']}.{extension}"
    response = FileResponse(stream, as_attachment=True, filename=filename, content_type=mime)
    patch_cache_control(response, private=True, no_store=True)
    return response
