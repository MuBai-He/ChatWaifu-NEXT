"""Bounded independent material extraction; attachments remain untrusted evidence."""

import asyncio
import json
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast

# Explicit worker outcomes. Other nonzero exits include import/startup failures.
_INVALID_INPUT = 65
_LIMIT_EXCEEDED = 66


class MaterialLimitExceeded(ValueError):
    pass


class MaterialReaderUnavailable(RuntimeError):
    pass


async def extract_material(name: str, content: bytes) -> str:
    suffix = Path(name).suffix.lower()
    if suffix not in {".txt", ".md", ".csv", ".json", ".pdf", ".docx", ".pptx"}:
        raise ValueError("material type requires an additional extraction adapter")
    value = await _extract(suffix, content)
    if not isinstance(value, str):
        raise ValueError("invalid material extraction result")
    return value


async def extract_pdf_pages(content: bytes) -> list[tuple[int, str]]:
    value = await _extract(".pdf", content, "--pages")
    if not isinstance(value, list):
        raise ValueError("invalid PDF extraction result")
    return [(index, page) for index, page in enumerate(cast(list[str], value), 1) if page]


async def _extract(suffix: str, content: bytes, *options: str) -> object:
    with tempfile.TemporaryDirectory(prefix="cw-material-") as temporary:
        path = Path(temporary) / ("input" + suffix)
        path.write_bytes(content)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "chatwaifu_runtime.agent.materials",
            str(path),
            *options,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(25):
                output, _ = await process.communicate()
            if process.returncode == _INVALID_INPUT:
                raise ValueError("invalid material")
            if process.returncode == _LIMIT_EXCEEDED or len(output) > 400_000:
                raise MaterialLimitExceeded("material exceeds extraction limits")
            if process.returncode:
                raise MaterialReaderUnavailable("material reader exited unexpectedly")
            try:
                value = json.loads(output)
                if options:
                    if isinstance(value, list) and all(
                        isinstance(page, str) for page in cast(list[object], value)
                    ):
                        return cast(list[str], value)
                elif isinstance(value, str):
                    return value
                raise MaterialReaderUnavailable("invalid material reader response")
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise MaterialReaderUnavailable("invalid material reader response") from error
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise


def extract(path: Path) -> str:
    import zipfile
    from xml.etree.ElementTree import fromstring

    if path.suffix in {".docx", ".pptx"}:
        with zipfile.ZipFile(path) as archive:
            if (
                sum(i.file_size for i in archive.infolist()) > 8_000_000
                or len(archive.infolist()) > 2000
            ):
                raise ValueError("archive expansion exceeded bound")
            names = (
                ["word/document.xml"]
                if path.suffix == ".docx"
                else sorted(
                    n
                    for n in archive.namelist()
                    if n.startswith("ppt/slides/slide") and n.endswith(".xml")
                )
            )
            text = "\n".join(
                " ".join(
                    e.text or "" for e in fromstring(archive.read(n)).iter() if e.tag.endswith("}t")
                )
                for n in names
            )
    elif path.suffix == ".pdf":
        text = "\n".join(pdf_pages(path))
    else:
        text = path.read_text(encoding="utf-8")
    return text[:96000]


def pdf_pages(path: Path) -> Iterator[str]:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(path)
        if len(reader.pages) > 200:
            raise MaterialLimitExceeded("PDF exceeded page bound")
        for page in reader.pages:
            yield page.extract_text()
    except PyPdfError as error:
        raise ValueError("unreadable PDF") from error


def archive_pdf_pages(path: Path) -> list[str]:
    pages: list[str] = []
    remaining = 64_000
    for text in pdf_pages(path):
        remaining -= len(text)
        if remaining < 0:
            raise MaterialLimitExceeded("PDF text exceeds the archive limit")
        pages.append(text.strip())
    return pages


if __name__ == "__main__":
    path = Path(sys.argv[1])
    try:
        value = archive_pdf_pages(path) if sys.argv[2:] == ["--pages"] else extract(path)
    except MaterialLimitExceeded:
        raise SystemExit(_LIMIT_EXCEEDED) from None
    except ValueError:
        raise SystemExit(_INVALID_INPUT) from None
    sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))
