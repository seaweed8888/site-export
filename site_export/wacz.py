"""Exchange bundles with ReplayWeb.page, Browsertrix, and ArchiveWeb.page as WACZ files."""

import hashlib
import json
from argparse import Namespace
from datetime import datetime, timezone
from io import BytesIO
from tempfile import TemporaryFile
from urllib.parse import parse_qsl, urlencode, urlsplit
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from warcio.archiveiterator import ArchiveIterator
from warcio.exceptions import ArchiveLoadFailed
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from . import __version__
from .archive import Archive
from .crawl import run_capture
from .network import REMOVED_HEADERS
from .policy import USER_AGENT, allowed_mime, crawl_url, mime_type, normalize_url, origin
from .replay import load_bundle, page_text

WARC_NAME = "data.warc.gz"


def search_key(url):
    """Build the sortable CDXJ key: reversed host, then lowercase path and sorted query."""
    parts = urlsplit(url.lower())
    host = ",".join(reversed(parts.hostname.split("."))) + (f":{parts.port}" if parts.port else "")
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return f"{host}){parts.path or '/'}" + (f"?{query}" if query else "")


def write_wacz(root, output):
    report, pages = load_bundle(root)
    with (ZipFile(root / "site.har.zip") as source, TemporaryFile() as warc,
          ZipFile(output, "x", compression=ZIP_DEFLATED) as target):
        writer = WARCWriter(warc, gzip=True, warc_version="WARC/1.1")
        index = []
        captured_at = {}
        for entry in json.loads(source.read("site.har"))["log"]["entries"]:
            request, response = entry["request"], entry["response"]
            if request["method"] != "GET":
                continue
            content = response["content"]
            body = source.read(content["_file"]) if content.get("_file") else b""
            started = datetime.fromisoformat(entry["startedDateTime"]).astimezone(timezone.utc)
            captured_at.setdefault(request["url"], started)
            headers = [(item["name"], item["value"]) for item in response["headers"]]
            record = writer.create_warc_record(
                request["url"], "response", payload=BytesIO(body), length=len(body),
                warc_headers_dict={"WARC-Date": started.strftime("%Y-%m-%dT%H:%M:%SZ")},
                http_headers=StatusAndHeaders(
                    f"{response['status']} {response['statusText']}".strip(),
                    [*headers, ("content-length", str(len(body)))], protocol="HTTP/1.1"),
            )
            offset = warc.tell()
            writer.write_record(record)
            index.append(f"{search_key(request['url'])} {started:%Y%m%d%H%M%S} " + json.dumps({
                "url": request["url"], "mime": mime_type(content["mimeType"]), "status": str(response["status"]),
                "digest": record.rec_headers.get_header("WARC-Payload-Digest"),
                "length": str(warc.tell() - offset), "offset": str(offset), "filename": WARC_NAME,
            }) + "\n")

        resources = []

        def add(path, data, compression=ZIP_DEFLATED):
            digest = hashlib.sha256(data).hexdigest()
            target.writestr(path, data, compress_type=compression)
            resources.append({"name": path.rsplit("/", 1)[-1], "path": path,
                              "hash": f"sha256:{digest}", "bytes": len(data)})

        # shortcut: holds the compressed WARC in memory, until captures outgrow --max-size-mb's 512 MB default.
        warc.seek(0)
        add(f"archive/{WARC_NAME}", warc.read(), ZIP_STORED)
        add("indexes/index.cdx", "".join(sorted(index)).encode("utf-8"))
        rows = [{"format": "json-pages-1.0", "id": "pages", "title": "All Pages"}]
        for page in pages:
            snapshot = root / page["snapshot"]
            stamp = captured_at.get(normalize_url(page["url"])) or min(captured_at.values())
            row = {"id": snapshot.stem, "url": page["url"], "title": page["title"],
                   "ts": stamp.strftime("%Y-%m-%dT%H:%M:%SZ")}
            if snapshot.suffix == ".html":
                row["text"] = page_text(snapshot.read_bytes())
            rows.append(row)
        add("pages/pages.jsonl", "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8"))
        package = json.dumps({
            "profile": "data-package", "wacz_version": "1.1.1", "title": pages[0]["title"] or report["start_url"],
            "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "software": f"Site Export {__version__}",
            "mainPageUrl": rows[1]["url"], "mainPageDate": rows[1]["ts"], "resources": resources,
        }, indent=2).encode("utf-8")
        target.writestr("datapackage.json", package)
        target.writestr("datapackage-digest.json", json.dumps({
            "path": "datapackage.json", "hash": f"sha256:{hashlib.sha256(package).hexdigest()}"}))
    print(f"Saved {len(index)} responses and {len(pages)} pages to {output}")
    return 0


def read_pages(bundle):
    """List the pages a person or crawler visited, main pages first."""
    pages = []
    for name in ("pages/pages.jsonl", "pages/extraPages.jsonl"):
        if name in bundle.namelist():
            rows = [json.loads(line) for line in bundle.read(name).splitlines() if line.strip()]
            pages.extend(crawl_url(row["url"]) for row in rows if row.get("url", "").startswith(("http://", "https://")))
    return list(dict.fromkeys(pages))


def check_package(bundle):
    package = bundle.read("datapackage.json")
    if "datapackage-digest.json" in bundle.namelist():
        signed = json.loads(bundle.read("datapackage-digest.json"))["hash"]
        if signed != f"sha256:{hashlib.sha256(package).hexdigest()}":
            raise ValueError("WACZ manifest failed integrity check")
    for resource in json.loads(package)["resources"]:
        algorithm, _, expected = resource["hash"].partition(":")
        if algorithm not in {"sha256", "md5"}:
            raise ValueError(f"unsupported WACZ hash: {algorithm}")
        with bundle.open(resource["path"]) as member:
            if hashlib.file_digest(member, algorithm).hexdigest() != expected:
                raise ValueError(f"WACZ file failed integrity check: {resource['path']}")


def read_responses(bundle, limit):
    """Yield decoded GET responses. Revisit records point at a body seen earlier."""
    for name in sorted(bundle.namelist()):
        if not (name.startswith("archive/") and name.endswith((".warc", ".warc.gz"))):
            continue
        with bundle.open(name) as stream:
            for record in ArchiveIterator(stream):
                url = record.rec_headers.get_header("WARC-Target-URI") or ""
                # Browsertrix stores POST responses under a rewritten GET URL.
                if (record.rec_type not in {"response", "revisit"} or record.http_headers is None
                        or not url.startswith(("http://", "https://")) or "__wb_method=" in url):
                    continue
                encoding = (record.http_headers.get_header("content-encoding") or "").lower()
                if encoding not in {"", "identity", "gzip", "deflate"}:
                    yield url, record, None
                    continue
                stream_body = record.content_stream()
                body = b""
                while len(body) <= limit and (chunk := stream_body.read(1024 * 1024)):
                    body += chunk  # a read can return less than it was asked for
                yield url, record, body if len(body) <= limit else None


def import_wacz(args):
    """Turn a WACZ into a bundle by rendering its pages from the archived responses only."""
    with ZipFile(args.wacz) as bundle:
        check_package(bundle)
        pages = read_pages(bundle)
        if not pages:
            raise ValueError("the WACZ lists no web pages")
        root = args.out.resolve()
        root.mkdir(parents=True, exist_ok=False)
        (root / "snapshots").mkdir()
        with Archive(root / "site.har.zip") as archive:
            bodies = {}
            saved = set()
            skipped = 0
            total = 0
            user_agent = {"user-agent": f"{USER_AGENT}/{__version__}"}
            try:
                for url, record, body in read_responses(bundle, args.max_resource_mb * 1024 * 1024):
                    status = int(record.http_headers.get_statuscode())
                    headers = {name.lower(): value for name, value in record.http_headers.headers
                               if name.lower() not in REMOVED_HEADERS | {"content-length"}}
                    digest = record.rec_headers.get_header("WARC-Payload-Digest")
                    if record.rec_type == "revisit":
                        body = archive.read(bodies[digest]) if digest in bodies else None
                    try:
                        url = normalize_url(url)
                        if "location" in headers:
                            headers["location"] = normalize_url(headers["location"], url, keep_fragment=True)
                    except ValueError:
                        body = None
                    if url in saved:
                        continue
                    if body is None or status == 206 or body and not allowed_mime(mime_type(headers.get("content-type", ""))):
                        skipped += 1
                        continue
                    total += len(body)
                    if total > args.max_size_mb * 1024 * 1024:
                        raise ValueError("the WACZ exceeds --max-size-mb")
                    saved.add(url)
                    started = record.rec_headers.get_header("WARC-Date").replace("Z", "+00:00")
                    saved_response = archive.add("GET", url, user_agent, status, headers, body, 0, started)
                    if digest:
                        bodies[digest] = saved_response
            except ArchiveLoadFailed as error:
                raise ValueError(f"the WACZ holds an unreadable WARC: {error}") from error
            print(f"Read {len(saved)} responses from {args.wacz.name}. Skipped {skipped} media, partial, or unreadable records.")
            options = {
                **{key: value for key, value in vars(args).items() if key not in {"wacz", "out"}},
                "url": pages[0], "seed": pages[1:], "offline": True, "max_pages": len(pages),
                "page_origin": sorted({origin(url) for url in pages}), "asset_origin": sorted({origin(url) for url in saved}),
                "path_prefix": "/", "no_sitemap": True, "contact": "", "delay": 0, "max_requests": 1,
            }
            archive.set("options", options)
            return run_capture(Namespace(**options), root, archive, {})
