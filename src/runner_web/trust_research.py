from __future__ import annotations

import re
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.responses import Response
from markdown_it import MarkdownIt

ARCHIVE = "metalex-investigation.zip"
FORMATS = {
    "csv": "text/csv",
    "json": "application/json",
    "txt": "text/plain",
    "md": "text/markdown",
}


@lru_cache(maxsize=1)
def evidence(root: Path) -> dict[str, bytes]:
    data = (root / "web" / "research" / ARCHIVE).read_bytes()
    with ZipFile(BytesIO(data)) as archive:
        files = {
            name: archive.read(name)
            for name in archive.namelist()
            if re.fullmatch(r"[a-z0-9-]+\.[a-z]+", name) and name.split(".")[1] in FORMATS
        }
    return {ARCHIVE: data, **files}


@lru_cache(maxsize=1)
def publication(root: Path) -> dict[str, Any]:
    records = evidence(root)
    data = records[ARCHIVE]
    markdown = records["metalex-investigation.md"].decode("utf-8-sig")
    _, _, body = markdown.split("\n\n", 2)
    renderer = MarkdownIt("commonmark", {"html": False}).enable("table")
    sections = []
    sources = {}
    for index, part in enumerate(body.split("\n## ")):
        title, content = part.split("\n", 1) if index else ("", part)
        tokens = renderer.parse(content)
        for token in tokens:
            children = token.children or []
            for pos, item in enumerate(children):
                if item.type == "link_open":
                    url = item.attrs["href"]
                    sources.setdefault(
                        url,
                        {
                            "url": url,
                            "label": children[pos + 1].content,
                            "domain": urlsplit(url).netloc,
                        },
                    )
        sections.append(
            {
                "id": f"section-{index}" if index else "intro",
                "title": title,
                "html": renderer.renderer.render(tokens, renderer.options, {}),
            }
        )
    return {
        "sections": sections,
        "sources": list(sources.values()),
        "digest": sha256(data).hexdigest(),
        "zip_size": len(data),
        "files": [
            {"name": name, "size": len(content)}
            for name, content in records.items()
            if name != ARCHIVE
        ],
    }


def download(root: Path, filename: str) -> Response:
    data = evidence(root).get(filename)
    if data is None:
        raise HTTPException(status_code=404, detail="Evidence file not found")
    return Response(
        data,
        media_type="application/zip" if filename == ARCHIVE else FORMATS[filename.split(".")[1]],
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "public, max-age=300, no-transform",
        },
    )
