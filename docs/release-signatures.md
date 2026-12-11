# Release Signatures

[Back to README](../README.md)

Releases signed by the Minisign workflow include a
`tuya_recordings.zip.minisig` signature and a public key. Keep a trusted copy of
[the repository's public key](../release-signing/tuya-recordings.minisign.pub).
Verify the downloaded ZIP with:

```sh
minisign -V -H -m tuya_recordings.zip -x tuya_recordings.zip.minisig -p tuya-recordings.minisign.pub
```

Signatures authenticate the archive bytes; they are not GitHub workflow
provenance attestations. Signing runs on GitHub without contacting Sigstore
or the development server. Manual workflow tests default to verification only;
attaching files to an existing release requires explicitly enabling `publish_signature`.

See the [security policy](../SECURITY.md#release-signatures) for key handling
and workflow protections.
