import errno
import os
import stat
import struct
import zlib
from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .common import NormalizationError
from .schemas import DartRequest

MAX_BYTES = 64 * 1024 * 1024


def read_archive(request: DartRequest) -> bytes:
    archive = request.input.archive
    root = os.getenv("DART_ARCHIVE_ROOT")
    day, filename = archive.relative_path.split("/")
    filing = request.raw_ref.document_id
    if day != request.input.receipt_date or filename not in {
        f"{filing}.zip",
        f"{filing}.{archive.sha256}.zip",
    }:
        raise NormalizationError("INVALID_ARCHIVE")
    if archive.size_bytes > MAX_BYTES:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    if not root:
        raise NormalizationError("TEMPORARY_UNAVAILABLE")

    # Open each validated component relative to its parent, without following links.
    try:
        with ExitStack() as stack:
            base = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, base)
            flags = os.O_RDONLY | os.O_NOFOLLOW
            folder = os.open(day, flags | os.O_DIRECTORY, dir_fd=base)
            stack.callback(os.close, folder)
            fd = os.open(filename, flags | os.O_NONBLOCK, dir_fd=folder)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != archive.size_bytes:
                raise NormalizationError("INVALID_ARCHIVE")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(archive.size_bytes + 1)
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            raise NormalizationError("INVALID_ARCHIVE") from exc
        raise NormalizationError("TEMPORARY_UNAVAILABLE") from exc
    if len(data) != archive.size_bytes or sha256(data).hexdigest() != archive.sha256:
        raise NormalizationError("INVALID_ARCHIVE")
    return data


class DocumentBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise NormalizationError("UNSUPPORTED_FORMAT")


def read_document(request: DartRequest) -> tuple[str, ET.Element]:
    data = read_archive(request)
    expected = request.raw_ref.document_id + ".xml"
    try:
        with ZipFile(BytesIO(data)) as archive:
            matches = [i for i in archive.infolist() if i.orig_filename.lower() == expected]
            if len(matches) != 1:
                raise NormalizationError("INVALID_ARCHIVE")
            entry = matches[0]
            if entry.file_size > MAX_BYTES or entry.flag_bits & 1:
                raise NormalizationError("UNSUPPORTED_FORMAT")
            xml = archive.read(entry)  # Read to EOF to validate the member CRC.
    except NotImplementedError as exc:
        raise NormalizationError("UNSUPPORTED_FORMAT") from exc
    except (BadZipFile, EOFError, OSError, ValueError, zlib.error, struct.error) as exc:
        raise NormalizationError("INVALID_ARCHIVE") from exc

    try:
        root = ET.fromstring(xml, parser=ET.XMLParser(target=DocumentBuilder()))
    except (ET.ParseError, ValueError, LookupError) as exc:
        raise NormalizationError("UNSUPPORTED_FORMAT") from exc
    body = root.find("BODY")
    if root.tag != "DOCUMENT" or body is None:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    return entry.filename, body
