# Contributing to ScreenLink

Thanks for helping out!

## Setup

```bash
git clone https://github.com/0xAstaaa/screenLink.git
cd screenLink
python -m pip install -e ".[dev]"
```

## Before opening a pull request

```bash
ruff check .          # lint
python -m pytest      # tests
python -m screenlink --source test   # try it without a real screen
```

CI runs the same checks on Windows, Linux and macOS for every pull request.

## Guidelines

- Keep pull requests focused on one change.
- If you change the host/receiver WebSocket protocol, update the docstring at the top of
  `screenlink/server.py` and the receiver in `screenlink/web/app.js` together.
- Say which OSes and browsers you tested on in the pull request.

## Releasing (maintainers)

1. Bump `__version__` in `screenlink/__init__.py` and commit.
2. Either push a tag: `git tag v0.2.0 && git push origin v0.2.0`,
   or go to **Actions → Release → Run workflow** and type `v0.2.0` in the version box.
3. The Release workflow builds Windows, Linux and macOS executables and publishes a GitHub Release.
   A manual run with an empty version box only builds the files (downloadable from the run page).
