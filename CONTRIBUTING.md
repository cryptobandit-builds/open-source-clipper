# Contributing

Thanks for helping improve Open Source Clipper!

1. Fork the repo and create a branch: `git checkout -b my-change`.
2. Set up: `python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"`.
3. Make your change. Keep the core pipeline dependency-light and configurable through
   `clipper/config.py` (environment variables), not hard-coded values.
4. Add or update tests in `tests/` and run `pytest`. Tests must not need network access,
   a GPU, or large model downloads.
5. Open a pull request describing what changed and why.

## Ground rules

- Never commit secrets, API keys, cookies, personal paths, or generated media.
  `.env`, `clips/` and `work/` are git-ignored for a reason.
- The web UI must stay self-contained: no external CDNs, trackers, or accounts.
- Be kind in issues and reviews.
