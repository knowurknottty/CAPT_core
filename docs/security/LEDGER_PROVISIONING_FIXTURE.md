# Exclusive new-ledger genesis provisioning fixture

This is an **offline fixture proof**, not ledger registration, writable
attachment, production isolation, or an EventStore migration. It changes no
existing ledger, event schema, CLI, IPC registration, or provider capability.
No private runtime database or lasting key is needed.

## Contract

* The caller supplies a trusted private scratch directory descriptor, a frozen
  `FixtureDescriptor(ledger_id, instance_id, domain, key_id)`, and a distinct
  ephemeral 32-byte fixture key. Only owner-private POSIX fixtures are covered.
  Example domains: `internal-meeting`, `development`, `production`,
  `per-project`. These are fixture labels, not recognized authorities. Use a
  distinct ledger and instance per project. The existing development ledger is
  not a fixture input and is left untouched.
* `provision_genesis(parent_fd, descriptor, key) -> FixturePin` exclusively
  creates a new, empty 0700 child; uses descriptor-relative, no-follow,
  exclusive creation for two 0600 files; writes an in-memory SQLite image
  (deliberately not an EventStore schema); and writes an authenticated genesis
  marker last. Each file and both directories are synced before returning a
  pin. The marker covers independent descriptor identity (device/inode for
  the scratch parent, root, marker and database), the exact SQLite image hash,
  namespace/key labels, version, and PR #261's authenticated AES-GCM genesis;
  the outer marker HMAC uses a derived, domain-separated key. Neither the
  external pin nor the disk files store key bytes.
* The caller retains the returned immutable `FixturePin` outside the fixture
  root under an independently trusted boundary. `attach_genesis(parent_fd,
  descriptor, key, pin) -> bytes` requires that pin and checks both declared
  names and descriptor identities, owner/mode/type, single file links, bytes
  and marker authentication. It checks a bounded SQLite image header and
  digest, denies extra entries (including sidecars), and hands back only
  authenticated immutable bytes. It never passes a path to SQLite, opens an
  on-disk writable database, rebinds based on its contents, or falls back to
  legacy. The fixture needs Python 3.11+ with SQLite serialization enabled to
  provision; the Python 3.10 baseline can import the fixture and fails closed
  when asked to provision.
* No auto-recovery or destructive cleanup. If interrupted before a pin is
  returned, any partial root remains quarantined by default: provision refuses
  the existing basename; attach requires an independently retained pin. Root
  permissions are not repaired during either operation. A newly chosen instance
  and key may be provisioned separately, never silently in place.

## Proof limits / release gates

File descriptor and snapshot checks are not protection against a compromised
owner, kernel, malicious filesystem or same-UID process with write authority.
Fixtures assume a private POSIX scratch filesystem, correctly established
parent fd, safe ownership/ACL setup and caller-owned pin/key lifecycle. The
pin only authorizes these genesis bytes; it is not a general event sequence
checkpoint, an attestation about a named live directory, or transferable
backup authorization. Sync and a real process-death fixture do not constitute
power-loss durability proof. Local pin/checkpoint copies stored alongside the
state cannot establish rollback detection. An append-only production protocol
requires an independently retained authenticated monotonic head/checkpoint,
explicit crash recovery and restore/re-enrollment policy, as well as
production key material and identity attested/provisioned outside this
fixture. Production SQLite/WAL open, migration and ongoing append authenticity
require a separately reviewed integration through the authoritative
RuntimeService/EventStore; not part of this proof.
