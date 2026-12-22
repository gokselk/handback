# Contributing to handback

## Set up a working copy

Clone the repository and link the plugin directory into omp:

```bash
git clone https://github.com/gokselk/handback.git
cd handback
omp plugin link ./plugins/handback
```

omp then loads handback from your clone. If you installed handback from the marketplace before, remove that copy first:

```bash
omp plugin uninstall handback@handback
```

The plugin code is in `plugins/handback/index.ts`. The marketplace catalog is `.omp-plugin/marketplace.json`.

## Run the tests

The tests start omp against a local mock LLM server, so they need no network access and no API key. You need `omp` on your `PATH` and Python 3.

```bash
python -m unittest discover -s tests -v
```

## Release a change

omp caches an installed plugin by its version. `omp plugin upgrade` without a plugin name, and `omp update --plugins --check`, find updates by comparing the catalog version with the installed version. A change that keeps the same version is not offered as an update.

To release a change:

1. Raise `version` in `plugins/handback/package.json`.
2. Set the same `version` on the `handback` entry in `.omp-plugin/marketplace.json`.
3. Commit and push to `main`.
