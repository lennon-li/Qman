# Qman

Qman reports subscription quota, cached usage, and dated model-cost references to local operators and automation. It has no runtime Python dependencies. Live reads use the native client for the configured account.

## Install

Use Python 3.11 or later. Start in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

A Git checkout, a source archive, or a wheel works with the same `qman` entry point. To install from a known version of a Git repository, pass its HTTPS Git URL and tag to pip.

## Try synthetic data

```sh
python examples/offline_demo.py
```

The example creates a temporary SQLite database, imports a synthetic Antigravity status line, and displays the recorded quota. It uses no provider login or model call.

## Read live quota

Copy [the example configuration](examples/qman.example.toml) to `~/.config/qman/config.toml`. Keep the profiles you use, set their paths and account labels, and sign in using the corresponding native clients. Use an explicit `--config PATH` to test a separate profile file.

```sh
qman consult --live --strict-live --provider agy --profile google-personal
qman audit --live --strict-live --provider all
```

Codex requires explicit consent because its native rate-limit API can renew its login. Add `--allow-managed-refresh` only for an authorized read. Strict-live consultation skips SQLite and labels unavailable or unconfigured providers.

See [configuration and migration](docs/configuration.md) for the provider setup, supported runtime versions, and how to retain existing ledger IDs. Cached consultations use `qman --db PATH consult` or `qman --db PATH audit`. Use `qman schema` to inspect the JSON contract.

## Test

```sh
python -m pip install -e '.[test]'
python -m pytest -q -p no:cacheprovider
python scripts/check-installed-package.py
```

The tests use synthetic sessions and offline fixtures. CI targets Linux with Python 3.11, 3.12, and 3.13.

## License

Qman's source and documentation use the [MIT License](LICENSE).
