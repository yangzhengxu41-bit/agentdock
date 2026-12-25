# Security Policy

## Reporting a Vulnerability
If you discover a security vulnerability (e.g., Zero-Trust lease bypass,
localhost API escalation, or virtual display helper issue), please contact the
maintainers privately via GitHub Security Advisories instead of filing a public issue.

## Security Model
- The AgentDock HTTP gateway binds strictly to `127.0.0.1:18765`.
- External AI callers are untrusted by default (`allow_agent_keep_alive=false`):
  `keep_alive=true`, `idle_timeout_s <= 0`, and policy modifications are blocked
  or clamped unless explicitly overridden by the local human owner.
- Paid Pro license verification uses offline RFC 8032 Ed25519 public-key
  cryptography. Private signing keys are never committed to any repository.
