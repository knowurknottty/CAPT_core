# New-ledger identity proof (fixture only)

The dedicated fixture module proves AES-GCM authentication of an independently
pinned ledger ID, instance ID, and versioned record coordinate. Genesis and
records use separate domains. Each fixture business ledger must receive its own
ephemeral key. An explicit same-key test keeps the identity/AAD control
independent of mere key inequality. Legacy ciphertext and plaintext are not
accepted by the v2 proof even with the same test key.

This module opens no files, provisions no lasting keys and registers no
runtime or provider interfaces. It does not establish atomic on-disk creation,
filesystem access control, full-store replay resistance, or authenticity of an
entire database based on one marker. It cannot detect replacement with an old
valid snapshot of the same ledger and instance without independently retained
monotonic checkpoint/head evidence.

Future wiring proposal (not implemented): inject an explicit new-store-only
identity/protector into EventStore, retain default legacy code unchanged, and
authenticate the pinned marker plus independently anchored storage identity
before migrations, permission repair, or authorization. Use private exclusive
creation and test torn provisioning or DB/header swap with SQLite sidecars.
Deny format/key/identity mismatch rather than trying the legacy constructor or
plaintext migration. Keep new store provider access disabled. When separately
authorized, a shared provider account needs one atomic cumulative budget
authority across all ledger namespaces; copying or independently replenishing
its remaining spend authority would multiply it.
