# Site Export usage guide

For installation and a first capture, see the [README](../README.md#installation).

## Set capture scope

Start with a URL you have permission to archive. By default Site Export follows pages on the starting origin, discovers additional URLs through sitemaps, and attempts up to 50 pages per run.

| Option | Use |
| --- | --- |
| `--path-prefix /guide` | Limit page discovery and navigation to a path subtree. |
| `--seed /guide/reference` | Add a page that links or sitemaps may miss. Repeat for multiple pages. |
| `--page-origin https://lessons.example.org` | Add a permitted origin for pages and their resources. |
| `--asset-origin https://assets.example.org` | Add a permitted resource origin, such as a CDN, API, or iframe host. |
| `--no-sitemap` | Discover pages from links and supplied seeds. |
| `--delay 0.5` | Set the minimum interval in seconds between requests to an origin. |
| `--max-pages 100` | Set the page-attempt budget for this run. |

See `site-export capture --help` for request, resource, byte, and time budgets.

### Choose a capture engine

- `--engine browser` renders pages in Chromium and captures JavaScript-driven content, screenshots, and configured interactions.
- `--engine static` captures HTTP documents and discoverable resources such as images and CSS dependencies. It skips JavaScript execution.
- `--engine auto` is the default. It tries Chromium and records a fallback if it continues with static capture.

Site Export honors robots rules and retry deadlines. The browser uses a fresh session, and capture skips state-changing requests and direct audio or video downloads. Coverage depends on the pages and interactions available within the scope.

## Record browser interactions

Pass `--scenario scenario.json` to browser capture for read-only interactions that need a click. The JSON maps page paths or URLs to ordered steps.

```json
{
  "/guide/example": [
    {"name": "Open simulator", "click": "#show-simulator", "expect": "#simulator"},
    {"name": "Run demo", "click": "#run-demo", "expect": "#result", "expect_number": 42}
  ]
}
```

Each step requires a `click` selector. Use `expect` to wait for a visible element and add an outcome assertion when the result matters.

| Field | Assertion |
| --- | --- |
| `expect_text` | Match the element's text with whitespace normalized. |
| `expect_number` | Match the element's numeric text, including decimal or scientific notation. |
| `expect_selected` | Match a select option value or a checkbox or radio button's checked state. Use a string for the option value and a boolean for checked state. |

Find the captured state ID in `pages.jsonl`. The replay command runs the steps up to that state.

```sh
site-export replay guide-bundle --state page-0001-02
```

## Resume a capture

Keep the full bundle directory. Its SQLite checkpoint stores completed responses, queued pages, timing samples, and origin holds. Resume uses the original scope.

```sh
site-export resume guide-bundle --max-pages 100
```

The console and `progress.json` show saved and queued pages. After two successful page captures, the ETA uses the median duration of up to 12 recent page captures and the size of the known queue. It can rise as discovery adds pages.

Check `report.json` for the stop reason and `retry_at_unix` before resuming after an origin pause. A timestamp gives the earliest retry for that origin. A null deadline indicates an access hold that requires review. If Pandoc was unavailable during capture, install it and run `resume` to regenerate Markdown from saved snapshots.

## Verify the bundle

Run these checks separately to distinguish archive integrity from browser replay.

```sh
site-export verify guide-bundle --archive-only
site-export verify guide-bundle
```

Archive-only verification checks saved response attachments without launching Chromium. Browser verification replays captured HTML pages, runs scenario assertions, and writes `verification.json` with page and step results, failed requests, and available screenshot comparisons. Requests absent from the archive are blocked during replay.

Browser verification checks up to 50 HTML pages by default. Increase `--max-pages` for a larger bundle and check `html_pages_not_checked` in the report.

For automation, a capture or resume can exit successfully with a usable partial bundle. Check `report.json` for its `status`, outstanding queue, and gap counts. Use `gaps.jsonl` for details, including historical gaps. Server-dependent features and unrecorded interactions can leave coverage gaps even when the known queue is empty.

## Export focused context

```sh
site-export context guide-bundle --question "How do I configure the client?" --token-budget 4000 --out client-context.md
```

The command ranks sections by word matches, preserves whole sections, and includes identifiable prerequisites and warnings when they fit. It uses a conservative UTF-8 byte ceiling for the budget. Pass a new file path to `--out` or omit it to write Markdown to standard output. When sharing the reading file, preserve its relative location to the bundle so links to Markdown, snapshots, screenshots, and archived images still resolve.

## Bundle files

| Path | Contents |
| --- | --- |
| `START_HERE.md` | Bundle entry point and capture status. |
| `site.har.zip` | HTTP metadata and deduplicated response bodies for replay. |
| `capture.sqlite` | Working checkpoint for resume. |
| `snapshots/` and `screenshots/` | Saved pages and interaction states. Screenshots require browser capture. |
| `agent/INDEX.md` and `agent/pages/` | Reading index and source-linked Markdown when conversion succeeds. |
| `pages.jsonl` | Page URLs, snapshots, links, and recorded states. |
| `progress.json` | Queue, ETA, and retry state. |
| `report.json` and `gaps.jsonl` | Capture summary and details of skipped or failed work. |
| `verification.json` | Results after browser verification. |
