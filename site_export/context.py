"""Build a question-focused reading view from a captured agent bundle."""

import json
import os
import re
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

from .crawl import read_jsonl
from .tutorial_to_context import label, output_name, web_url

HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+|$)(.*?)\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
LINK = re.compile(r"(?P<image>!)?\[[^\]\n]*\]\((?:<(?P<angle>[^>\n]+)>|(?P<plain>[^()\s]+))")
SUPPORT = re.compile(r"\b(prerequisites?|requirements?|warnings?|cautions?|compatibility|before you (?:begin|start))\b", re.I)
WORDS = re.compile(r"[^\W_]+")
STOP_WORDS = set("a an and are can do does for from how i in is me of on or tell the to what when where which with you".split())


def words(text):
    return set(WORDS.findall(text.casefold()))


def sections(text, source):
    """Yield whole Markdown sections and the headings that contain them."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines[:3]):
        if line.strip() == f"Source URL: <{source}>":
            del lines[index]
            break
    headings = []
    section = []
    fence = ""
    for line in lines:
        delimiter = FENCE.match(line)
        if fence:
            if delimiter:
                marker, rest = delimiter.groups()
                if marker[0] == fence[0] and len(marker) >= len(fence) and not rest.strip():
                    fence = ""
        elif delimiter:
            marker, rest = delimiter.groups()
            if marker[0] == "~" or "`" not in rest:
                fence = marker
        else:
            heading = HEADING.match(line)
            if heading:
                content = "".join(section).strip("\r\n")
                if content.strip() and HEADING.fullmatch(content) is None:
                    yield " / ".join(title for _, title in headings), content
                level = len(heading[1])
                while headings and headings[-1][0] >= level:
                    headings.pop()
                headings.append((level, re.sub(r"[ \t]+#+[ \t]*$", "", heading[2])))
                section = []
        section.append(line)
    content = "".join(section).strip("\r\n")
    if content.strip() and HEADING.fullmatch(content) is None:
        yield " / ".join(title for _, title in headings), content


def bundle_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"capture path falls outside the bundle: {relative}")
    return path


def file_link(path, base):
    try:
        relative = Path(os.path.relpath(path, base)).as_posix()
    except ValueError:
        relative = path.as_posix()
    return quote(relative, safe="/:")


def archive_images(archive_path):
    if not archive_path.is_file():
        return {}
    with ZipFile(archive_path) as archive:
        entries = json.loads(archive.read("site.har"))["log"]["entries"]
        members = set(archive.namelist())
    images = {}
    for entry in entries:
        response = entry["response"]
        content = response["content"]
        member = content.get("_file")
        if (200 <= response["status"] < 300 and content["mimeType"].startswith("image/")
                and member in members and re.fullmatch(r"resources/[a-f0-9]{64}", member)):
            images[entry["request"]["url"]] = member
    return images


def build_context(root: Path, question: str, token_budget: int, *, link_base: Path | None = None) -> str:
    """Return source-linked Markdown with a conservative UTF-8 byte ceiling."""
    if token_budget <= 0 or not question.strip():
        raise ValueError("provide a question and positive token budget")
    query = words(question)
    query = query - STOP_WORDS or query
    if not query:
        raise ValueError("question must contain a letter or number")

    root = root.resolve()
    link_base = (link_base or Path.cwd()).resolve()
    archive = bundle_path(root, "site.har.zip")
    manifest = bundle_path(root, "pages.jsonl")
    if not manifest.is_file():
        raise ValueError("bundle has no pages.jsonl")
    records = []
    for page in read_jsonl(manifest):
        records.extend([page, *page.get("states", ())])

    excerpts = []
    by_document = {}
    by_url = {}
    seen = set()
    for record in records:
        if "snapshot" not in record:
            continue
        snapshot = bundle_path(root, record["snapshot"])
        document = bundle_path(root, Path("agent/pages") / output_name(snapshot.name))
        if not document.is_file():
            continue
        source = web_url(record["url"])
        if not source:
            continue
        for heading, body in sections(document.read_text(encoding="utf-8"), source):
            key = (source, heading, body)
            if key in seen:
                continue
            seen.add(key)
            index = len(excerpts)
            excerpts.append((record, source, heading, body, document, snapshot))
            by_document.setdefault(document, []).append(index)
            by_url.setdefault(source, []).append(index)
    if not excerpts:
        raise ValueError("bundle has no converted agent sections")

    scores = {}
    for index, (record, _, heading, body, _, _) in enumerate(excerpts):
        labels = query & words(f"{record.get('title', '')} {record.get('name', '')} {heading}")
        matches = query & words(body)
        if labels or matches:
            scores[index] = (len(labels | matches), 3 * len(labels) + len(matches))
    if not scores:
        raise ValueError("no archived section matched the question")

    images = archive_images(archive)
    archive_link = file_link(archive, link_base)

    def render(index):
        record, source, heading, body, document, snapshot = excerpts[index]
        scope = f" | {label(heading)}" if heading else ""
        links = [
            f"<{source}>{scope}",
            f"[Full Markdown]({file_link(document, link_base)})",
            f"[Saved snapshot]({file_link(snapshot, link_base)})",
        ]
        if record.get("name"):
            links.append(f"Recorded state {label(record['name'])}")
        if record.get("screenshot"):
            screenshot = bundle_path(root, record["screenshot"])
            links.append(f"[Screenshot]({file_link(screenshot, link_base)})")
        image_members = {}
        for match in LINK.finditer(body):
            if match["image"]:
                target = web_url(match["angle"] or match["plain"], source)
                if target in images:
                    image_members[images[target]] = None
        image_notes = "".join(
            f"\n- [Archived image]({archive_link}) at `{member}`" for member in image_members
        )
        return " · ".join(links) + image_notes + "\n\n" + body

    def related(index):
        document = excerpts[index][4]
        neighbors = [
            other for other in by_document[document] if other != index and SUPPORT.search(excerpts[other][2])
        ]
        # shortcut: follow explicit prerequisite links one level, until the bundle records dependencies.
        for other in [index, *neighbors]:
            _, source, heading, body, _, _ = excerpts[other]
            for line in body.splitlines():
                if not (SUPPORT.search(heading) or SUPPORT.search(line)):
                    continue
                for match in LINK.finditer(line):
                    if match["image"]:
                        continue
                    target = web_url(match["angle"] or match["plain"], source)
                    linked = by_url.get(target)
                    if linked:
                        prerequisite = next(
                            (item for item in linked if SUPPORT.search(excerpts[item][2])), linked[0]
                        )
                        neighbors.append(prerequisite)
        return list(dict.fromkeys(other for other in neighbors if other != index))

    prefix = "# Agent context\n\n"
    omitted_note = "\n\n*Some matching or related sections exceeded the budget.*"
    selected = {}
    requested = set(scores)
    size = len(prefix) + 1
    for index in sorted(scores, key=scores.get, reverse=True):
        if index in selected:
            continue
        neighbors = related(index)
        requested.update(neighbors)
        for group in [[index, *neighbors], [index]]:
            additions = {key: render(key) for key in group if key not in selected}
            cost = sum(len(text.encode("utf-8")) + 2 for text in additions.values())
            complete = requested <= (selected.keys() | additions.keys())
            reserve = 0 if complete else len(omitted_note)
            if size + cost - 2 + reserve <= token_budget:
                selected.update(additions)
                size += cost
                break
    if not selected:
        raise ValueError("token budget is too small for a complete matching section")

    note = omitted_note if requested - selected.keys() else ""
    return prefix + "\n\n".join(selected.values()) + note + "\n"
