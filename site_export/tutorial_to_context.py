#!/usr/bin/env python3
"""Turn an authorized local tutorial export into an agent-readable folder.

Requirements: Python 3.10+, Pandoc on PATH, and `python -m pip install lxml pypdf`.
Run: python tutorial_to_context.py ./tutorial-export ./agent-context

Inputs: an HTML, Markdown, text, or PDF file, or a directory of such files.
If the export lacks canonical URLs, pass --source-map urls.json. Map paths
relative to the input directory (using /) to their original https:// URLs.
For a single file, use its filename as the key. No network requests are made.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from lxml import etree, html
from pypdf import PdfReader
from pypdf.errors import PyPdfError


DOCUMENT_TYPES = {".html", ".htm", ".md", ".markdown", ".txt", ".pdf"}
IMAGE_TYPES = {".avif", ".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}
CONTENT_XPATH = (
    "(//main | //*[@role='main'])[1] | "
    "(//article)[1][not(//main or //*[@role='main'])]"
)


KEPT_ATTRIBUTES = {"href", "src", "alt", "title", "colspan", "rowspan", "start", "class"}
CODE_LANGUAGE = re.compile(r"(?:^|\s)(?:language|lang|highlight-source|highlight)-([\w+#.-]+)")
PERMALINKS = {"", "#", "¶", "§", "🔗", "\u200b", "link", "permalink"}


def web_url(value, base=""):
    if not value:
        return None
    try:
        parts = urlsplit(urljoin(base, value.strip()))
    except ValueError:
        return None
    if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
        return urlunsplit(parts._replace(fragment=""))
    return None


def flat_text(value):
    return " ".join(value.split())


def label(value):
    return flat_text(value).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def output_name(relative):
    stem = relative.rsplit(".", 1)[0]
    slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:64] or "document"
    digest = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}.md"


def local_target(root, path, reference):
    try:
        parts = urlsplit(reference)
    except ValueError:
        return None
    if parts.scheme or parts.netloc or not parts.path:
        return None
    decoded = unquote(parts.path)
    if decoded.startswith("/"):
        candidate = (root / decoded.lstrip("/")).resolve()
    else:
        candidate = (path.parent / decoded).resolve()
    if not candidate.is_relative_to(root):
        return None
    candidates = [candidate]
    if candidate.is_dir():
        candidates.append(candidate / "index.html")
    if candidate.name and not candidate.suffix and candidate.is_relative_to(root):
        candidates.append(candidate.with_suffix(".html"))
    for option in candidates:
        if option.is_file() and option.resolve().is_relative_to(root):
            return option.resolve()
    return None


def find_pandoc():
    """Find Pandoc on PATH or inside the pypandoc_binary package."""
    found = shutil.which("pandoc")
    if not found:
        try:
            import pypandoc
            found = pypandoc.get_pandoc_path()
        except (ImportError, OSError):
            pass
    return found


def plain_code(block):
    """Reduce a highlighted code block to its text and language, without line numbers."""
    wrappers = [block, *block.iterdescendants("code"), *list(block.iterancestors("div", "figure"))[:2]]
    language = next((match[1] for item in wrappers if (match := CODE_LANGUAGE.search(item.get("class", "")))), "")
    for element in block.xpath(
        ".//*[contains(@class, 'line-number') or contains(@class, 'linenumber') or contains(@class, 'lineno')]"
    ):
        element.drop_tree()
    for element in block.xpath(".//br | .//div"):
        # Some highlighters end a line with <br>, a <div>, or both instead of a newline.
        if element.tag == "br" or not (element.find(".//br") is not None or element.text_content().endswith("\n")):
            element.tail = "\n" + (element.tail or "").removeprefix("\n")
    text = block.text_content()
    tail = block.tail
    block.clear()
    block.tail = tail
    code = etree.SubElement(block, "code")
    code.text = text
    if language:
        block.set("class", language)


def clean_lesson(main):
    """Drop page furniture and presentation so that the Markdown holds only lesson content."""
    for template in main.xpath(".//template[@shadowrootmode]"):
        template.drop_tag()
    for element in main.xpath(
        ".//script | .//style | .//nav | .//footer | .//form | "
        ".//noscript | .//template | .//button[not(@aria-expanded) or @aria-haspopup] | .//*[@hidden] | .//*[@role='navigation'] | "
        ".//*[@role='search'] | .//*[@role='dialog'] | .//dialog | "
        ".//*[@aria-hidden='true'][self::span or self::svg or self::i or self::a]"
    ):
        element.drop_tree()
    for button in main.xpath(".//button"):
        # What is left opens a section, so its label is the section's title.
        if button.xpath("ancestor::*[self::h1 or self::h2 or self::h3 or self::h4 or self::h5 or self::h6]"):
            button.drop_tag()
        else:
            button.tag = "p"
    for drawing in main.xpath(".//svg"):
        # Keep a diagram's labels. An icon has none.
        labels = flat_text(" ".join(item.text_content() for item in drawing.xpath(".//text | .//foreignobject")))
        drawing.tail = (f" {labels} " if labels else "") + (drawing.tail or "")
        drawing.drop_tree()
    for anchor in main.xpath("(.//h1 | .//h2 | .//h3 | .//h4 | .//h5 | .//h6)//a[starts-with(@href, '#')]"):
        if flat_text(anchor.text_content()).casefold() in PERMALINKS:
            anchor.drop_tree()
        else:
            anchor.drop_tag()
    for block in main.xpath(".//pre"):
        plain_code(block)


def read_html(path, root, output, filenames, xpath, source_override):
    parser = html.HTMLParser(no_network=True)
    tree = html.document_fromstring(path.read_bytes(), parser=parser)
    base = tree.xpath("string((//head/base[@href])[1]/@href)")
    canonical = tree.xpath(
        "string((//head/link[contains(concat(' ', normalize-space(@rel), ' '), "
        "' canonical ')])[1]/@href)"
    )
    og_url = tree.xpath("string((//head/meta[@property='og:url'])[1]/@content)")
    source_url = source_override or web_url(canonical, base) or web_url(og_url, base)

    content = tree.xpath(xpath)
    if content and isinstance(content[0], etree._Element):
        main = content[0]
    elif xpath == CONTENT_XPATH:
        main = tree.find("body")
    else:
        raise ValueError("content XPath did not select an element")
    if main is None:
        raise ValueError("HTML has no body")

    clean_lesson(main)
    title = flat_text(main.xpath("string((.//h1)[1])"))
    title = title or flat_text(tree.xpath("string((//title)[1])")) or path.stem
    for element in main.xpath(".//a[@href] | .//img[@src or @data-src]"):
        is_image = element.tag == "img"
        attribute = "src" if is_image else "href"
        original = (element.get(attribute) or "").strip()
        if is_image and (not original or original.startswith("data:")):
            original = element.get("data-src", "").strip()  # lazy loaders start with a placeholder
            element.attrib.pop("src", None)
        if not original or original.startswith("#"):
            continue
        target = local_target(root, path, original)
        if target in filenames and not is_image:
            fragment = urlsplit(original).fragment
            new_value = filenames[target] + (f"#{fragment}" if fragment else "")
            element.set(attribute, new_value)
        elif is_image and target and target.suffix.lower() in IMAGE_TYPES:
            asset_id = hashlib.sha256(target.relative_to(root).as_posix().encode()).hexdigest()[:16]
            asset = output / "assets" / f"{asset_id}{target.suffix.lower()}"
            asset.parent.mkdir(exist_ok=True)
            if not asset.exists():
                shutil.copyfile(target, asset)
            element.set(attribute, f"../assets/{asset.name}")
        elif web_url(original):
            element.set(attribute, original)
        elif (source_url or web_url(base)) and web_url(original, source_url or base):
            element.set(attribute, urljoin(source_url or base, original))
        else:
            element.attrib.pop(attribute, None)

    for element in main.iter(etree.Element):
        for name in set(element.attrib) - KEPT_ATTRIBUTES:
            del element.attrib[name]
        if element.tag != "pre":
            element.attrib.pop("class", None)
    result = subprocess.run(
        [find_pandoc(), "--sandbox", "--from=html-native_divs-native_spans", "--to=gfm", "--wrap=none"],
        input=html.tostring(main, encoding="unicode"),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=60,
        check=True,
    )
    return title, source_url, result.stdout.strip()


def read_pdf(path):
    pdf = PdfReader(path)
    title = str((pdf.metadata or {}).get("/Title") or path.stem)
    sections = []
    missing = []
    for index, page in enumerate(pdf.pages, start=1):
        page_text = (page.extract_text() or "").strip()
        if page_text:
            sections.append(f"## Page {index}\n\n{page_text}")
        else:
            missing.append(index)
    if missing:
        pages = ", ".join(map(str, missing))
        sections.append(f"> No extractable text on PDF page(s) {pages}.")
    if len(missing) == len(pdf.pages):
        raise ValueError("PDF has no extractable text. Use an OCR export.")
    return flat_text(title), "\n\n".join(sections), missing


def export(input_path, output, xpath, source_map):
    path = input_path.resolve(strict=True)
    output = output.resolve()
    if output.exists():
        raise ValueError(f"choose a new output directory: {output}")
    root = path if path.is_dir() else path.parent
    documents = sorted(path.rglob("*")) if path.is_dir() else [path]
    filenames = {
        item: output_name(item.relative_to(root).as_posix())
        for item in documents
        if item.suffix.lower() in DOCUMENT_TYPES
        and not item.is_symlink()
        and item.is_file()
        and item.resolve().is_relative_to(root)
    }
    if not filenames:
        raise ValueError("no supported documents found")
    if any(item.suffix.lower() in {".html", ".htm"} for item in filenames) and not find_pandoc():
        raise ValueError("Pandoc is required for HTML conversion. Run `python -m pip install pypandoc_binary`.")
    (output / "pages").mkdir(parents=True)
    records = []
    for document, filename in filenames.items():
        relative = document.relative_to(root).as_posix()
        extension = document.suffix.lower()
        source_url = source_map.get(relative)
        try:
            missing = []
            if extension in {".html", ".htm"}:
                title, source_url, content = read_html(
                    document, root, output, filenames, xpath, source_url
                )
            elif extension == ".pdf":
                title, content, missing = read_pdf(document)
            else:
                content = document.read_text(encoding="utf-8-sig").strip()
                heading = re.search(r"^#\s+(.+)$", content, flags=re.MULTILINE)
                title = flat_text(heading.group(1)) if heading else document.stem
            if not content:
                raise ValueError("selected content is empty")
            context_file = f"pages/{filename}"
            metadata = f"Source URL: <{source_url}>" if source_url else f"Source file: {relative}"
            heading = "" if content.startswith("# ") else f"# {title}\n\n"
            (output / context_file).write_text(
                f"{heading}{metadata}\n\n{content}\n", encoding="utf-8"
            )
            record = {
                "title": title,
                "input_file": relative,
                "source_url": source_url,
                "context_file": context_file,
                "status": "ok",
            }
            if missing:
                record["pdf_pages_without_text"] = missing
        except (ValueError, OSError, etree.LxmlError, PyPdfError, subprocess.SubprocessError) as error:
            record = {"input_file": relative, "status": "error", "error": str(error)}
        records.append(record)

    successes = [record for record in records if record["status"] == "ok"]
    failures = [record for record in records if record["status"] == "error"]
    index = ["# Tutorial index", "", "Open the relevant pages and cite their source URLs when available.", ""]
    for record in successes:
        source = f' · <{record["source_url"]}>' if record["source_url"] else ""
        index.append(f'- [{label(record["title"])}]({record["context_file"]}){source}')
    if failures:
        index.extend(["", "## Files that could not be converted", ""])
        index.extend(f'- {record["input_file"]}' for record in failures)
        index.append("\nSee `manifest.jsonl` for error details.")
    (output / "INDEX.md").write_text("\n".join(index) + "\n", encoding="utf-8")
    with (output / "manifest.jsonl").open("w", encoding="utf-8") as manifest:
        for record in records:
            manifest.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"Converted {len(successes)} of {len(records)} documents.")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", type=Path, help="authorized export file or directory")
    parser.add_argument("output", type=Path, help="new directory for the agent context")
    parser.add_argument("--content-xpath", default=CONTENT_XPATH, help="override HTML main-content selection")
    parser.add_argument("--source-map", type=Path, help="JSON mapping from input paths to original URLs")
    args = parser.parse_args()
    try:
        source_map = json.loads(args.source_map.read_text(encoding="utf-8-sig")) if args.source_map else {}
        if not isinstance(source_map, dict) or any(
            not isinstance(url, str) or not web_url(url) for url in source_map.values()
        ):
            raise ValueError("source map must map relative filenames to HTTP or HTTPS URLs")
        return export(args.input, args.output, args.content_xpath, source_map)
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
