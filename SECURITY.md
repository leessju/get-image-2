# Security Policy

## Supported versions

This project is a lightweight agentic skill and CLI. Security fixes are handled on the `main` branch.

## Reporting a vulnerability

Please do **not** open a public issue for vulnerabilities involving secrets, credential leakage, unsafe file handling, or API misuse.

Report privately through GitHub's security advisory flow if available, or contact the repository owner through their public GitHub profile.

When reporting, include:

- A short summary of the issue.
- Reproduction steps or a minimal proof of concept.
- Impact and affected files.
- Any suggested fix, if known.

## Secret handling

- Never commit `.env` files, Codex auth/session files, or other credentials.
- The CLI delegates generation to `codex exec --json` and relies on the user's existing Codex CLI login/session instead of reading an OpenAI API key.
- Generated examples and issue reports should not include private prompts, private images, or API response bodies containing secrets.
