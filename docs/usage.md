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

Pass `--browser-executable` to use another Chromium build, or set `SITE_EXPORT_BROWSER` to make it the default. The value `cloakbrowser` selects the newest build in `~/.cloakbrowser`. Site Export still sends its own `SiteExport` user agent. CloakBrowser hides page errors, so captures made with it omit `javascript_error` gaps.

Site Export honors robots rules and retry deadlines. The browser uses a fresh session unless you have signed in to the site through Site Export, and capture skips state-changing requests and direct audio or video downloads. Coverage depends on the pages and interactions available within the scope.

## Capture a site that needs an account

Use an account you hold, on a site whose terms let you keep a copy. Start the capture as usual. When the start page asks for a sign-in, Site Export first tries the sign-ins you already saved. If none works, press Enter for a link or type `t` to sign in from the terminal. The capture continues when the site loads. `record` and `resume` work the same way.

The link shows the page that the background browser is on. If the site emails you a sign-in link, paste it into the box at the top. The link works only on your computer and stops working when you finish. Password managers cannot fill in the page, but you can paste into it.

The terminal shows the text of each sign-in page and asks for its fields. Leave a field empty to see the page's buttons, or type `link` there to finish in your browser. Google sign-in, CAPTCHAs, and unusual forms need the link.

Site Export asks only when you run the command in a terminal. In a script, or for a site that shows public pages until you sign in, run `login` first and choose **Done** after the site loads:

```sh
site-export login "https://lessons.example.org/"
site-export "https://lessons.example.org/"
```

Every sign-in goes into one profile, `~/.site-export/profile.json`. Later captures use it automatically, and so do other sites that share the same account page. Scripts can use it without a terminal. You sign in again only when a site ends the session. The file can open your accounts, so keep it private. Delete it to forget every sign-in.

The profile is a saved list of cookies and site storage, not a Chromium profile folder. Chromium deletes session-only cookies from a profile folder when it closes, and many sign-ins depend on them.

| Option | Use |
| --- | --- |
| `--signed-out` | Ignore the saved sign-in and never ask for one. |
| `--window` | Open a normal browser window instead of printing a link. Use it if the site blocks background browsers or you use a screen reader. `login`, `record`, and `replay` accept it too. |
| `--session FILE` | Use another file instead of the profile, such as one for a second account. Pass it to `login` and `capture`. |

Session cookies go only to the origins that set them. They never enter the bundle, but the pages do, so check a signed-in bundle for private content before you share it. Capture skips sign-out links and records pages your account cannot open as `access_denied` gaps.

If the session expires or the site starts refusing it, capture asks you to sign in again. Without a terminal, it stops and keeps the remaining pages queued. Run `login`, then `resume` the bundle.

Two kinds of sign-in are not supported: sites that keep the session in IndexedDB, and apps that load lessons through POST requests or an `Authorization` header. Their pages appear in `gaps.jsonl`.

## Record a lesson by hand

Use `record` when the sequence matters or is hard to describe in a scenario file.

```sh
site-export record "https://lessons.example.org/unit-1" --out unit-1
```

Open the link it prints, work through the lesson, then choose **Done**. Each document becomes a page, and each click becomes a step with its own snapshot and screenshot. `verify` and `replay --state` run the same steps offline. Typed text, drag gestures, and clicks inside iframes are not recorded as steps.

## Script browser interactions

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

Check `report.json` for the stop reason and `retry_at_unix` before resuming after an origin pause. A timestamp gives the earliest retry for that origin. A null deadline indicates an access hold that requires review. If Pandoc was unavailable during capture, install it from [pandoc.org](https://pandoc.org/installing.html) and run `resume` to regenerate Markdown from saved snapshots.

## Verify the bundle

Run these checks separately to distinguish archive integrity from browser replay.

```sh
site-export verify guide-bundle --archive-only
site-export verify guide-bundle
```

Archive-only verification checks saved response attachments without launching Chromium. Browser verification replays captured HTML pages, runs scenario assertions, and writes `verification.json` with page and step results and failed requests. Requests absent from the archive are blocked during replay.

Each page and step also gets scores that compare the capture with its replay:

| Field | Meaning |
| --- | --- |
| `screenshot_match` | Share of matching pixels, from 0 to 1. A page below 0.98 is marked `review`. |
| `text_match` | Similarity of the readable text, from 0 to 1. |
| `resources` | Responses that loaded (`good`) or failed (`bad`) during capture and replay. |

A request that capture already listed in `gaps.jsonl`, such as blocked analytics, does not mark a page for review.

Browser verification checks up to 50 HTML pages by default. Increase `--max-pages` for a larger bundle and check `html_pages_not_checked` in the report.

For automation, a capture or resume can exit successfully with a usable partial bundle. Check `report.json` for its `status`, outstanding queue, and gap counts. Use `gaps.jsonl` for details, including historical gaps. Server-dependent features and unrecorded interactions can leave coverage gaps even when the known queue is empty.

## Export focused context

```sh
site-export context guide-bundle --question "How do I configure the client?" --token-budget 4000 --out client-context.md
```

The command ranks sections by word matches, preserves whole sections, and includes identifiable prerequisites and warnings when they fit. It uses a conservative UTF-8 byte ceiling for the budget. Pass a new file path to `--out` or omit it to write Markdown to standard output. When sharing the reading file, preserve its relative location to the bundle so links to Markdown, snapshots, screenshots, and archived images still resolve.

## Save plain HTML

```sh
site-export html guide-bundle --out guide-html
site-export html guide-bundle --out guide-single --single-file
site-export html guide-bundle --out step --single-file --state page-0001-02
```

The first form writes a folder whose pages link to each other and to saved resources. `--single-file` embeds resources in each page, and `--state` exports one page or interaction state. Exports show each page as it was captured, without scripts. Use `replay` for working interactions.

Audit this export, or one from another tool, with `check-links`:

```sh
site-export check-links guide-html
```

It prints JSON that separates `broken` local links, `unrewritten` links to the original site, and `external` links. It exits with status 1 if it finds broken or unrewritten links. Links to pages you did not capture count as unrewritten. Add `--site https://docs.example.org` for exports without canonical links.

## Exchange WACZ files

```sh
site-export wacz guide-bundle --out guide.wacz
site-export import lesson.wacz --out lesson-bundle
```

Open a `.wacz` file in [ReplayWeb.page](https://replayweb.page). Import accepts archives from Browsertrix and ArchiveWeb.page, checks their hashes, and renders each listed page from the archive without contacting the site. The result is a normal bundle, so `verify`, `context`, and `html` all work on it. Import skips audio, video, and Brotli-compressed responses.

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
