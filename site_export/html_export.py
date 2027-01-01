"""Write a browsable HTML copy of a bundle, and audit the links of any HTML export."""

import base64
import hashlib
import json
import mimetypes
import shutil
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

from lxml import etree, html

from .engines import CSS_URL, css_links, dom_assets, html_base, parse_html
from .policy import REDIRECT_CODES, crawl_url, mime_type, normalize_url, origin
from .replay import load_bundle

HTML_TYPES = {"text/html", "application/xhtml+xml"}
# Snapshots hold the finished page, so scripts would run twice or fail away from their server.
REMOVED = (
    "//script | //noscript | //base | //meta[@http-equiv] | "
    "//link[contains(@rel, 'preload') or contains(@rel, 'prefetch') or contains(@rel, 'preconnect') or @rel='manifest']"
)


class HtmlExport:
    def __init__(self, archive, output, pages, single_file):
        self.archive = archive
        self.output = output
        self.pages = pages
        self.single_file = single_file
        self.missing = set()
        self.assets = {}
        self.entries = {}
        for entry in json.loads(archive.read("site.har"))["log"]["entries"]:
            if entry["request"]["method"] == "GET":
                self.entries[entry["request"]["url"]] = entry["response"]

    def find(self, url):
        for _ in range(10):
            response = self.entries.get(url)
            if not response or response["status"] not in REDIRECT_CODES:
                break
            url = normalize_url(response["redirectURL"], url)
        if response and response["status"] < 300 and response["content"].get("_file"):
            return url, mime_type(response["content"]["mimeType"]), self.archive.read(response["content"]["_file"])
        return None

    def asset(self, value, base, folder, active=()):
        """Return a data URI or a saved file's path, or the original URL if it was not captured."""
        try:
            url = normalize_url(value, base)
        except ValueError:
            return value
        fragment = urlsplit(value).fragment
        found = None if url in active else self.find(url)
        if found is None:
            self.missing.add(url)
            return url
        if url not in self.assets:
            address, mime, body = found
            if mime == "text/css":
                body = self.css(body.decode("utf-8", errors="replace"), address, "", (*active, url)).encode("utf-8")
            elif mime in HTML_TYPES:
                # An embedded frame has no folder of its own, so its page links stay on the web.
                body = self.document(body, address, "", None if self.single_file else "../", (*active, url))
            if self.single_file:
                self.assets[url] = f"data:{mime};base64,{base64.b64encode(body).decode()}"
            else:
                suffix = Path(urlsplit(address).path).suffix.lower()
                if mimetypes.guess_type("name" + suffix)[0] != mime:
                    suffix = mimetypes.guess_extension(mime) or ""
                name = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16] + suffix
                (self.output / "assets").mkdir(exist_ok=True)
                (self.output / "assets" / name).write_bytes(body)
                self.assets[url] = name
        prefix = "" if self.single_file else folder
        return prefix + self.assets[url] + (f"#{fragment}" if fragment else "")

    def css(self, text, base, folder, active=()):
        def replace(match):
            value = next(group for group in match.groups() if group)
            if value.startswith(("data:", "#")):
                return match[0]
            reference = self.asset(value, base, folder, active).replace('"', "%22")
            return f'@import "{reference}"' if match[4] else f'url("{reference}")'
        return CSS_URL.sub(replace, text)

    def document(self, body, url, folder, page_folder, active=()):
        """Point a document's links at saved pages and its resources at saved copies."""
        document = parse_html(body)
        base = html_base(document, url)
        for element in document.xpath(REMOVED):
            element.drop_tree()
        for element in document.iter(etree.Element):
            for name in [name for name in element.attrib if name.startswith("on")]:
                del element.attrib[name]
            for name in ("integrity", "crossorigin", "nonce", "loading"):
                element.attrib.pop(name, None)
            if element.tag == "link":
                names = ("href",) if set(element.get("rel", "").lower().split()) & {
                    "stylesheet", "icon", "apple-touch-icon"} else ()
            elif element.tag in {"image", "use"}:
                names = ("href", "xlink:href", "{http://www.w3.org/1999/xlink}href")
            else:
                names = ("src", "poster") + (("data",) if element.tag == "object" else ())
            for name in names:
                value = element.get(name, "").strip()
                if not value or value.startswith(("data:", "blob:", "#", "about:", "javascript:")):
                    continue
                element.set(name, self.asset(value, base, folder, active))
            if element.get("srcset") and "data:" not in element.get("srcset"):
                # The browser fetched one size. Offer only saved sizes, or other screens would go online.
                candidates = [(self.asset(part.split()[0], base, folder, active), part.split()[1:])
                              for part in element.attrib.pop("srcset").split(",") if part.split()]
                saved = [" ".join([address, *size]) for address, size in candidates
                         if not address.startswith(("http://", "https://"))]
                if saved:
                    element.set("srcset", ", ".join(saved))
            if element.get("style"):
                element.set("style", self.css(element.get("style"), base, folder, active))
            if element.tag == "style" and element.text:
                element.text = self.css(element.text, base, folder, active)
            if element.tag in {"a", "area"} and element.get("href"):
                element.set("href", self.page_link(element.get("href"), base, page_folder))
            if element.tag == "form":
                element.attrib.pop("action", None)
        head = document.find("head")
        if head is None:
            head = etree.Element("head")
            document.insert(0, head)
        for element in head.xpath("./meta[@charset] | ./link[@rel='canonical']"):
            element.drop_tree()
        head.insert(0, head.makeelement("link", rel="canonical", href=url))
        head.insert(0, head.makeelement("meta", charset="utf-8"))
        return html.tostring(document, encoding="utf-8", doctype="<!DOCTYPE html>")

    def page_link(self, value, base, page_folder):
        try:
            route = crawl_url(value, base)
        except ValueError:
            return value if value.startswith(("#", "mailto:", "tel:")) else "#"
        if route in self.pages and page_folder is not None:
            fragment = urlsplit(value).fragment
            return page_folder + self.pages[route] + (
                f"#{fragment}" if fragment and not urlsplit(route).fragment else "")
        return normalize_url(value, base, keep_fragment=True)


def write_html(root, output, single_file=False, state_id=None):
    _, pages = load_bundle(root)
    names = {}
    records = []
    for page in pages:
        states = [state for state in page["states"] if state["status"] == "captured"]
        for record in (page, *states):
            name = Path(record["snapshot"]).name
            if state_id is None or Path(name).stem == state_id:
                records.append((record, name))
        names.update({page["url"]: Path(page["snapshot"]).name, page["requested_url"]: Path(page["snapshot"]).name})
    if not records:
        raise ValueError("choose a captured page or state ID from pages.jsonl")
    if state_id:
        names = {}  # one exported file has no neighbours to link to
    output.mkdir(parents=True, exist_ok=False)
    with ZipFile(root / "site.har.zip") as archive:
        export = HtmlExport(archive, output, names, single_file)
        for record, name in records:
            snapshot = root / record["snapshot"]
            if snapshot.suffix == ".html":
                (output / name).write_bytes(export.document(snapshot.read_bytes(), record["url"], "assets/", ""))
            else:
                shutil.copyfile(snapshot, output / name)
    rows = "\n".join(f'<li><a href="{name}">{escape(record.get("title") or record.get("name") or name)}</a> '
                     f'<small>{escape(record["url"])}</small></li>' for record, name in records)
    (output / "index.html").write_text(
        f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><title>Saved pages</title></head>'
        f"<body><h1>Saved pages</h1><ul>\n{rows}\n</ul></body></html>\n", encoding="utf-8")
    print(f"Saved {len(records)} pages to {output / 'index.html'}. "
          f"{len(export.missing)} resources were not in the archive and keep their web address.")
    return 0


def check_links(root, sites=()):
    """Sort an export's links into broken local files, leftover site URLs, and external links."""
    files = sorted(path for path in root.rglob("*") if path.suffix.lower() in {".html", ".htm", ".css"} and path.is_file())
    if not files:
        raise ValueError(f"no HTML files found in {root}")
    sites = {origin(crawl_url(site)) for site in sites}
    links = []
    for path in files:
        if path.suffix.lower() == ".css":
            links.extend((path, value) for value in css_links(path.read_text(encoding="utf-8", errors="replace")))
            continue
        try:
            document = parse_html(path.read_bytes())
        except etree.LxmlError:
            links.append((path, ""))
            continue
        for value in document.xpath("//link[@rel='canonical']/@href"):
            if value.startswith(("http://", "https://")):
                sites.add(origin(normalize_url(value)))
        links.extend((path, value) for value in [*document.xpath("//a/@href | //area/@href"), *dom_assets(document)])

    result = {"files_checked": len(files), "broken": [], "unrewritten": [], "external": []}
    for path, value in dict.fromkeys(links):
        row = {"file": path.relative_to(root).as_posix(), "link": value}
        try:
            parts = urlsplit(value.strip())
        except ValueError:
            result["broken"].append(row)
            continue
        if parts.scheme in {"http", "https"} or parts.netloc:
            address = value.strip() if parts.scheme else "https:" + value.strip()
            own = origin(address) in sites or not parts.scheme and origin("http:" + value.strip()) in sites
            result["unrewritten" if own else "external"].append(row)
        elif not parts.scheme and parts.path:
            local = unquote(parts.path)
            target = root / local.lstrip("/") if local.startswith("/") else path.parent / local
            if not (target.is_file() or (target / "index.html").is_file()):
                result["broken"].append(row)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(bool(result["broken"] or result["unrewritten"]))
