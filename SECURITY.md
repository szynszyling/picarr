# Security

## Reporting a problem

Please report vulnerabilities privately through **Security → Report a vulnerability** on the GitHub repository, not in a public issue.

## What Picarr expects

Picarr is built for one person or household on a trusted network. It can rewrite and move the files in your music library, so treat access to it like access to those files.

- Set a password. Use a long random one: there is no lockout after wrong guesses.
- Picarr speaks plain HTTP. To reach it from outside your network, use a VPN or a reverse proxy that adds TLS. A proxy can also rate-limit sign-ins.
- `PICARR_ALLOW_UNAUTHENTICATED_LAN=1` turns the password off. Anyone who can reach the port can then change your files.
- There is one account. Picarr has no users or permissions.

## What is sent to other services

- **MusicBrainz and Cover Art Archive:** search terms, identifiers and `PICARR_CONTACT`, when you look something up.
- **AcoustID:** audio fingerprints, only if you configure a key and ask for identification.
- **Hosts linked as cover art on a release:** an image request without your contact address.
