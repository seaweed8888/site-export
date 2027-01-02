# Site Export

Capture permitted websites for offline replay and source-linked Markdown. Site Export saves recorded pages, assets, and HTTP responses in a Playwright-compatible HAR archive and reports gaps in the capture.

## Installation

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run one command. uv supplies Python if you don't have it.

```sh
uv tool install git+https://github.com/seaweed8888/site-export
```

With Python 3.11 or later and Git, `python -m pip install git+https://github.com/seaweed8888/site-export` works too. Run `python -m site_export` if the `site-export` command is outside your PATH.

The first capture downloads Chromium, which takes about 1 GB of disk space.

## Quick start

Use a site you have permission to archive.

```sh
site-export "https://docs.example.org/"
```

Site Export saves up to 50 linked pages in a new `site-export-docs.example.org` folder and prints the command that opens them. If the site needs an account, you can sign in through a link or type your details in the terminal. The capture then continues by itself.

To save one section of a site and check the result:

```sh
site-export capture "https://docs.example.org/guide/" --path-prefix /guide --engine browser --out guide-bundle
site-export replay guide-bundle
site-export verify guide-bundle
```

Open `guide-bundle/START_HERE.md` for the bundle index. Review `report.json` and `gaps.jsonl` for capture coverage. After verification, `verification.json` shows which pages and recorded actions replayed successfully.

| Command | Use |
| --- | --- |
| `capture` | Save linked pages and resources within a defined scope. This is the default when you give only a URL. |
| `login` | Sign in before a capture, for sites that show public pages until you do. |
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

The browser runs in the background. Choose how to sign in when Site Export asks:

- **Link:** open it to see the background browser's page in your own browser. Type there, paste a code, or open a sign-in link from your email. This works with any sign-in page.
- **Terminal:** type `t`, then answer each question the site asks. Google sign-in and CAPTCHAs need the link.

What you type goes to the site and is never saved. Every sign-in is kept in one profile, `~/.site-export/profile.json`, so you sign in once. Sites that share an account page, such as several courses from one provider, share the sign-in too.

Some sites show public pages until you sign in. For those, sign in first and choose **Done**:

```sh
site-export login "https://lessons.example.org/"
site-export "https://lessons.example.org/"
```

[Signed-in captures](docs/usage.md#capture-a-site-that-needs-an-account)

## Use a bundle with an agent

Open `agent/INDEX.md` to browse the Markdown export. Share `report.json` and `gaps.jsonl` when the agent needs to assess coverage. For a focused reading file, pass a question and a budget.

```sh
site-export context guide-bundle --question "How do I configure the client?" --token-budget 4000 --out client-context.md
```

The export keeps matching sections and code blocks intact and links them to source pages and saved evidence. [Usage guide](docs/usage.md#export-focused-context)

## Documentation

- [Usage guide](docs/usage.md) covers scope, sign-in, recording, resuming, verification, exports, and bundle files.
- [Contributing](CONTRIBUTING.md) explains local testing.
