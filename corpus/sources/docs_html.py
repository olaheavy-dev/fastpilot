"""FastAPI docs: mirrored MkDocs Material HTML -> clean Markdown files.

Converts raw HTML documentation (MkDocs Material) into clean Markdown suitable for
ingestion by Haystack. The caller passes the input and output folders.

Each output file starts with ``source_html`` (forward slashes) and ``title`` frontmatter.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString
from markdownify import markdownify  # type: ignore[import-untyped]

SKIP_FILES = {"404.html"}

MIN_CONTENT_LENGTH = 50

# MkDocs Material noise selectors to strip
NOISE_SELECTORS = [
    "script",
    "style",
    "noscript",
    "link",
    "meta",
    "header.md-header",
    "div.md-sidebar",
    "div.md-sidebar--primary",
    "div.md-sidebar--secondary",
    "footer.md-footer",
    "div.md-search",
    "aside.md-banner",  # today's sponsor/announcement bar (outside the article, but dropped if it is inside)
    "nav.md-nav",
    'form[data-md-component="palette"]',
    '[data-md-component="announce"]',
    '[data-md-component="skip"]',
    '[data-md-component="search"]',
]

# "banner" is not here: the site's chrome is removed by ``aside.md-banner`` above, and a block with "banner" in
# its class inside the article is page content.
GENERIC_NOISE_PATTERNS = re.compile(r"breadcrumb|pagination|cookie|^ad$|^ads$", re.IGNORECASE)


def find_content_container(soup: BeautifulSoup) -> Tag | None:
    """Find the main content container using MkDocs Material selector with fallbacks."""
    container = soup.select_one("article.md-content__inner")
    if container:
        return container
    container = soup.find("article")
    if container:
        return container
    container = soup.find("main")
    if container:
        return container
    return soup.find("body")


def strip_noise(container: Tag) -> None:
    """Remove noise elements from the content container in-place."""
    for selector in NOISE_SELECTORS:
        for el in container.select(selector):
            el.decompose()

    # Generic noise patterns (class/id based)
    for el in list(container.find_all(True)):
        attrs = getattr(el, "attrs", None) or {}
        class_attr = attrs.get("class")
        classes = " ".join(class_attr) if isinstance(class_attr, list) else str(class_attr or "")
        el_id = str(attrs.get("id") or "")
        if GENERIC_NOISE_PATTERNS.search(classes) or GENERIC_NOISE_PATTERNS.search(el_id):
            el.decompose()


def handle_admonitions(container: Tag) -> None:
    """Convert MkDocs admonitions to blockquote format."""
    for admonition in container.select("div.admonition"):
        admonition_type = "Note"
        class_attr = admonition.get("class")
        classes: list[str] = list(class_attr) if isinstance(class_attr, list) else []
        for cls in classes:
            if cls != "admonition":
                admonition_type = cls.capitalize()
                break

        title_el = admonition.select_one(".admonition-title")
        if title_el:
            title_text = title_el.get_text(strip=True)
            if title_text:
                admonition_type = title_text
            title_el.decompose()

        inner_html = admonition.decode_contents()
        replacement = BeautifulSoup(
            f"<blockquote><p><strong>{admonition_type}:</strong></p>{inner_html}</blockquote>",
            "lxml",
        )
        blockquote = replacement.find("blockquote")
        if blockquote:
            admonition.replace_with(blockquote)


def handle_images(container: Tag) -> None:
    """Replace images with [Image: alt] placeholders, unwrap glightbox wrappers."""
    # Unwrap glightbox links first
    for link in container.select("a.glightbox"):
        link.unwrap()

    # Replace img tags with alt text placeholders
    for img in container.find_all("img"):
        alt_attr = img.get("alt")
        alt = str(alt_attr).strip() if alt_attr else ""
        if alt:
            img.replace_with(NavigableString(f"[Image: {alt}]"))
        else:
            img.replace_with(NavigableString(""))


def handle_code_markup(container: Tag) -> None:
    """Remove presentational HTML wrappers inside code/pre blocks while preserving text."""
    tags = ("span", "font", "u", "b", "i")
    for selector in [f"{parent} {tag}" for parent in ("pre", "code") for tag in tags]:
        for el in container.select(selector):
            el.unwrap()


def handle_mathjax(container: Tag) -> None:
    """Preserve LaTeX content from arithmatex-wrapped elements."""
    for math_el in container.select(".arithmatex"):
        # Find the script or annotation element with LaTeX source
        script = math_el.find("script", type=re.compile(r"math/tex"))
        if script:
            latex = script.string or ""
            math_el.replace_with(NavigableString(f"${latex}$"))
            continue
        # MathJax v3 uses annotation with encoding="application/x-tex"
        annotation = math_el.find("annotation", encoding="application/x-tex")
        if annotation:
            latex = annotation.string or ""
            math_el.replace_with(NavigableString(f"${latex}$"))


def clean_markdown(text: str) -> str:
    """Clean up converted markdown output."""
    # Remove MkDocs heading permalink artifacts rendered by markdownify.
    text = re.sub(r'\[¶\]\([^)]*?"Permanent link"\)', "", text)
    # Normalize mirrored redirect links that referenced deleted .1.html files.
    text = text.replace(".1.html", ".html")
    # Remove presentational HTML tags that leak from terminal/code examples.
    text = re.sub(r"</?(?:span|font|u|b|i)\b[^>]*>", "", text)
    # Collapse 3+ consecutive blank lines to 2
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Remove residual md- class references
    text = re.sub(r"\{\.md-[^}]*\}", "", text)
    # Remove residual data-md-* attributes
    text = re.sub(r'data-md-\w+="[^"]*"', "", text)
    # Strip leading/trailing whitespace
    return text.strip()


def process_html_file(html_file: Path, raw_dir: Path, verbose: bool = False) -> tuple[str | None, str]:
    """Process one HTML file and return ``(markdown_with_frontmatter, "")``.

    Returns ``(None, reason)`` when the file is skipped or cannot be read.
    """
    try:
        html_content = html_file.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, f"read error: {e}"

    soup = BeautifulSoup(html_content, "lxml")

    container = find_content_container(soup)
    if container is None:
        return None, "no content container found"

    # Strip noise elements
    strip_noise(container)

    # Handle special content elements
    handle_admonitions(container)
    handle_images(container)
    handle_mathjax(container)
    handle_code_markup(container)

    for header_link in container.select("a.headerlink"):
        header_link.decompose()

    # Convert to markdown
    markdown_content = cast(
        str,
        markdownify(
            str(container),
            heading_style="ATX",
            strip=["iframe", "video", "audio"],
        ),
    )

    # Clean output
    markdown_content = clean_markdown(markdown_content)

    # Check minimum content threshold
    if len(markdown_content) < MIN_CONTENT_LENGTH:
        return None, f"below minimum length ({len(markdown_content)} chars)"

    # Build frontmatter (forward slashes on every platform)
    rel_path = html_file.relative_to(raw_dir).as_posix()
    title_tag = soup.find("title")
    title_text = title_tag.get_text(strip=True) if title_tag else ""

    output = f"---\nsource_html: {rel_path}\ntitle: {title_text}\n---\n\n{markdown_content}"

    if verbose:
        print(f"  [{len(html_content)} bytes HTML -> {len(markdown_content)} chars MD] {rel_path}")

    return output, ""


def collect_html_files(raw_dir: Path) -> list[Path]:
    """Collect all HTML files from the raw directory, excluding skip list."""
    files: list[Path] = []
    for html_file in sorted(raw_dir.rglob("*.html")):
        if html_file.name in SKIP_FILES:
            continue
        # Skip files in asset directories
        parts = html_file.relative_to(raw_dir).parts
        if any(p in ("assets", "Images", "search") for p in parts):
            continue
        files.append(html_file)
    return files


def _remove_stale_pages(out_dir: Path, written: list[Path]) -> None:
    """Delete Markdown pages under ``out_dir`` that this run did not write, then any folders left empty.

    The build loads every ``*.md`` in the folder, so a page removed upstream (or now skipped) must go.
    """
    if not out_dir.exists():
        return
    keep = {p.resolve() for p in written}
    for page in out_dir.rglob("*.md"):
        if page.resolve() not in keep:
            page.unlink()
    for folder in sorted((d for d in out_dir.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()


def convert_tree(raw_dir: Path, out_dir: Path, *, verbose: bool = False) -> list[Path]:
    """Convert every page under ``raw_dir`` to Markdown under ``out_dir`` (same folders, ``.md``).

    Returns the files written. Pages that are skipped (too short, unreadable) are listed on stdout. Markdown
    pages already in ``out_dir`` that this run did not write are deleted, so the folder matches the source.
    """
    written: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    for html_file in collect_html_files(raw_dir):
        rel_path = html_file.relative_to(raw_dir)
        result, reason = process_html_file(html_file, raw_dir, verbose=verbose)
        if result is None:
            skipped.append((rel_path, reason))
            if verbose:
                print(f"  [SKIP] {rel_path}: {reason}")
            continue
        output_path = out_dir / rel_path.with_suffix(".md")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(result, encoding="utf-8")
        written.append(output_path)

    _remove_stale_pages(out_dir, written)
    print(f"Converted {len(written)} pages, skipped {len(skipped)}")
    for path, reason in skipped:
        print(f"  {path}: {reason}")
    return written
