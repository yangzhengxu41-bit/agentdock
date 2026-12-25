# Contributing to AgentDock

Thanks for contributing!

## Developer Certificate of Origin (DCO)
All pull requests require signing off your commits to confirm you have the right
to submit the work under Apache-2.0:

```bash
git commit -s -m "feat: your change description"
```

This adds `Signed-off-by: Your Name <email>` to the commit message.

## Development & Tests
```bash
./install_core.sh
.venv/bin/python -m unittest discover -s tests -v
```

## Security Issues
Please do NOT open public issues for security vulnerabilities. See `SECURITY.md`.
