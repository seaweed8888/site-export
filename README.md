# Site Export

Capture permitted websites for offline replay and source-linked Markdown. Site Export saves recorded pages, assets, and HTTP responses in a Playwright-compatible HAR archive and reports gaps in the capture.

## Installation

Use Python 3.11 or later. Install Chromium for browser capture and replay. The `pandoc` extra adds the Pandoc converter for Markdown export. Leave it out if Pandoc is already on your PATH.

```sh
git clone https://github.com/seaweed8888/site-export.git
cd site-export
python -m pip install ".[pandoc]"
python -m playwright install chromium
```

Run `python -m site_export` if the `site-export` command is outside your PATH.

## Quick start

Replace the example URL and path prefix with a section of a site you have permission to archive. Choose a new output directory.

```sh
site-export capture "https://docs.example.org/guide/" --path-prefix /guide --engine browser --out guide-bundle
site-export replay guide-bundle
site-export verify guide-bundle
```

Open `guide-bundle/START_HERE.md` for the bundle index. Review `report.json` and `gaps.jsonl` for capture coverage. After verification, `verification.json` shows which pages and recorded actions replayed successfully.

| Command | Use |
| --- | --- |
| `login` | Sign in by hand once and save the session for later captures. |
| `capture` | Save linked pages and resources within a defined scope. |
| `record` | Browse by hand and save each page and click as a replayable step. |
| `resume` | Continue from a saved queue after an interruption, budget limit, or cooldown. |
| `replay` | Open a captured page or recorded interaction in Chromium offline. |
| `verify` | Check archive integrity and replay recorded pages and actions. |
| `context` | Select source-linked Markdown sections for an agent's question. |
| `html` | Save plain HTML files that open without a server, as a folder or one file per page. |
| `check-links` | Find broken links and leftover site URLs in any HTML export. |
| `wacz` | Save a bundle for ReplayWeb.page or Browsertrix. |
| `import` | Turn a WACZ file from Browsertrix or ArchiveWeb.page into a bundle. |

## Sites that need an account

```sh
site-export login "https://lessons.example.org/" --session ~/.site-export/lessons.json
site-export capture "https://lessons.example.org/" --session ~/.site-export/lessons.json --out lessons
```

The first command opens a browser window. Sign in, then close it. [Signed-in captures](docs/usage.md#capture-a-site-that-needs-an-account)

## Use a bundle with an agent

Open `agent/INDEX.md` to browse the Markdown export. Share `report.json` and `gaps.jsonl` when the agent needs to assess coverage. For a focused reading file, pass a question and a budget.

```sh
site-export context guide-bundle --question "How do I configure the client?" --token-budget 4000 --out client-context.md
```

The export keeps matching sections and code blocks intact and links them to source pages and saved evidence. [Usage guide](docs/usage.md#export-focused-context)

## Documentation

- [Usage guide](docs/usage.md) covers scope, sign-in, recording, resuming, verification, exports, and bundle files.
- [Contributing](CONTRIBUTING.md) explains local testing.
