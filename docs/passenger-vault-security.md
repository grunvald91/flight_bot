# Passenger vault: quantum-resilience and key custody

Scope: server-side passenger profiles and encrypted checkout results; format PP3.
This is a release checklist, not proof of the production configuration.

## Cryptographic decision

Keep AES-256-GCM for both data and DEK wrapping. PP3 already uses random
256-bit DEKs, a separate 256-bit KEK, authenticated owner/purpose/field
binding and versioned KEK rotation. ML-KEM (FIPS 203) establishes a shared
secret across an asymmetric trust boundary; it is not a replacement for
AES, and adding a local KEM key alongside the same local KEK would not
address server compromise. Use supported hybrid TLS where both endpoints
support it; do not claim quantum-resistant end-to-end delivery to Tutu
without negotiating and verifying the actual connection.

References:
- https://csrc.nist.gov/projects/post-quantum-cryptography/faqs
- https://csrc.nist.gov/pubs/fips/203/final
- https://www.nist.gov/publications/recommendation-key-management-part-1-general-1

## Production release gate (operator, read-only first)

- Identify the actual passenger web service and its runtime account.
  Verify that the KEK is supplied through a dedicated systemd credential
  or independently controlled secret service, not in git, DB backups,
  deployment archives or an unnecessarily shared environment. Check
  permissions without printing key bytes, environment dumps or passport data.
- Verify that key and database backup access are separate. Check retention,
  encryption, restore permissions and deletion policy. A source snapshot
  excluding databases does not establish how actual database backups are made.
- Confirm old key IDs are unique and refer to immutable key material. Never
  replace bytes under an existing ID. Preserve old KEKs until all retained
  ciphertext requiring them is migrated or expires, including checkout
  results and backups. Test a restore using synthetic profiles first.
- Check every sensitive network hop, including reverse proxy and Tutu MCP
  TLS negotiation. No passport values in chat, AI prompts, logs, traces,
  analytics, temporary files or error responses. Confirm on synthetic data.
- Verify isolated user access, wrong-owner rejection, ciphertext tampering,
  purpose separation, key rotation and rollback. Do not book real tickets
  during security testing.
- Record only pass/fail, dates and non-secret configuration evidence.
  Do not paste credentials or live passenger records into issues or CI logs.

## Migration and rollback

No PP3 data migration is needed for stricter keyring configuration parsing.
Before deploying, validate the actual credential format without exporting
it. Invalid or ambiguous configurations must fail closed; correct the
configuration before restart. Do not generate a replacement KEK on startup.
Do not rotate live keys or change TLS settings as part of this patch.
If subsequently rotating a KEK, stage a new ID alongside the old one,
verify restore and rewrap, and account for in-flight booking fingerprints
(which use the active KEK and can require a fresh confirmation).

No production attestation is implied until the checks above are evidenced.
