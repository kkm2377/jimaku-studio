# Security Policy

## Credential & Secret Handling

- Jimaku Studio never ships embedded personal API keys, service account JSONs, or OAuth client secrets.
- Configure credentials strictly through local environment files (`backend/.env`, git-ignored) or local extension storage (`chrome.storage.local`).

## Network Exposure Guidelines

- By default, `ALLOW_REMOTE_WRITES=false` restricts all state-changing routes (`POST`, `PUT`, `PATCH`, `DELETE`) to loopback clients and limits CORS to `chrome-extension://` origins.
- Do **not** expose the local FastAPI backend (`:8000`) directly to the public internet. Use trusted local networks or an authenticated private tunnel if remote access is needed.

## Reporting a Vulnerability

If you discover a security issue, please open a private security advisory on GitHub or contact the maintainer through GitHub before disclosing it publicly.
