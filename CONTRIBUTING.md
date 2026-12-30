# Contributing

Thank you for wanting to contribute to NetMapGuard!

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

## Checks before a PR

```bash
pytest tests/ -v
```

## Building an executable

```bash
pip install pyinstaller
pyinstaller netmapguard.spec
```

A `vX.Y.Z` tag starts the CI, which builds the Windows/macOS/Linux binaries and publishes the release.

## License

This project is licensed under the MIT License.
