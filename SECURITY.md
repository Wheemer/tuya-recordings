# Security Policy

## Release signatures

Future release ZIPs are signed with Minisign. The trusted public key is
`release-signing/tuya-recordings.minisign.pub`. Signatures authenticate the
archive bytes; they are not GitHub build-provenance attestations.

Signing credentials are held only in the restricted `release-signing` Actions
environment (restricted to main) and a root-only location outside the development Git checkout.
The private key is password-encrypted. Pull-request checks use disposable test
keys and cannot access production signing credentials.

Before signing, automation checks the GitHub asset digest, archive version,
and every archive file against a release tag contained in main. It verifies
the signature before uploading it and never replaces an existing ZIP.
Release events dispatch the signer on protected main, not on tag-specific
workflow code. Manual tests default to verification only and do not upload
or change release assets.

## Supported versions

Security fixes are made against the latest released version of Tuya Recordings.

## Reporting a vulnerability

Please do not open a public issue for a suspected security vulnerability.

Use GitHub's private vulnerability reporting form for this repository:
https://github.com/Wheemer/tuya-recordings/security/advisories/new

Include the affected version, a clear reproduction or proof of concept, and any
relevant logs with secrets removed. We will acknowledge the report privately,
investigate it, and coordinate a fix before public disclosure.
