# Contributing to Site Export

Use Python 3.11 or later and put Pandoc on your PATH. From the repository root, install the project in an isolated Python environment.

```sh
python -m pip install -e .
python -m playwright install chromium
python -m unittest discover -s tests -v
```

On Linux, use `python -m playwright install --with-deps chromium` if the browser's system dependencies are missing.

## Validation

The suite runs against a local HTTP fixture. It covers crawl scope, archived assets, interruption recovery, cooldown persistence, and Markdown export. The browser test closes the origin before replay and checks the outcome of recorded actions. It also removes a required API response and checks that verification flags the affected step.

[GitHub Actions](.github/workflows/acceptance.yml) runs the suite on Windows, macOS, and Linux. It sets `SITE_EXPORT_REQUIRE_BROWSER=1` so the browser check must run. For a local browser release check, set the same environment variable before running the suite.

## Pull requests

Describe the user-visible behavior, how you verified it, and any effect on existing bundles. Use the local fixture for reproducible capture and replay tests. Update the [usage guide](docs/usage.md) when command options, output files, or verification behavior change.
