# Contributing to T3 Companion

Thank you for your interest in contributing!

## Guidelines

1. **Zero external runtime dependencies:** Keep `src/t3_companion/` pure Python 3.13 standard library.
2. **Security first:** Follow the 4-tier permission model (`READ` / `ACTION` / `CONFIRM` / `DENY`), avoid `shell=True`, never log secrets, and treat all external inputs as untrusted.
3. **Clean-room commits:** Never commit personal domains, user IDs, tokens, or local config files.
4. **Tests required:** Every new skill, integration, or bug fix must include unit tests under `tests/`, including negative/security test cases where relevant.

## Local Verification

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m t3_companion check-config --config config.example.toml
python3 -m compileall -q src tests
```

## Security Issues

If you discover a security vulnerability, please open a private security advisory rather than posting exploit details publicly.
