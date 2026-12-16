# Security Policy

- Keep API keys and service credentials in the git-ignored local environment or in a secure environment variable. Never put them in Chrome extension storage, test fixtures, or deployment ZIP files.
- Jimaku listens on loopback by default. Do not expose the backend to the internet. On trusted LANs, an explicit interface bind changes who can reach it; read access and downloaded subtitles may contain sensitive material.
- The viewer loads only the SRT you choose and does not call a backend. The web studio uses same-origin requests. Configure API mode only if you authorize your selected provider to process the audio or text involved.
- Report vulnerabilities via a private GitHub security advisory instead of posting proof-of-concept material or secrets in a public issue.
