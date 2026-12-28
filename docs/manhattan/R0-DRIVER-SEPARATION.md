# R0 driver separation: offline development boundary

**Status:** source-level, not an installed service or R0 qualification.
Do not point this seam at a live CAPT state directory, an existing keychain
item, a provider endpoint, or a paid key. No launch/install command is approved
by this document.

## Authority split

- The trusted CAPT service process owns the already approved/attached manifest,
  ledger, explicit scratch state key, compiled request bodies and offline pipe
  factory. The driver does not supply actor, body, provider, transport,
  authority, clock, grant issuance, or commit identity.
- The thin driver sends only a fixed operation, grant ID and call ID via a
  length-bounded Unix socket. The server pins the actual kernel peer UID,
  rejects root/same-UID enrollment, refuses unknown operations/extra fields,
  derives command IDs internally, and uses actual RuntimeService reservation,
  stream execution and receipt lookup. No automatic retry after disconnect.
- Only single **probe** dispatch and receipt query are exposed in this
  revision: serializing the burst via individual calls is denied. J14/J15
  must be addressed before exposing a whole-burst request.
- The explicit scratch key is injected directly into EventStore encryption,
  not looked up via environment, user home or Keychain. Existing unrelated
  EventStore construction keeps its existing behavior. A private existing
  directory, marker, raw 32-byte key and existing ledger.sqlite3 are required.
  This is not an approval signature or a guarantee of an authenticated
  history. CAPT/service code with the key remains trusted.

## Deployment preconditions (must be proved, not just configured)

1. Nominate two different, non-root, non-admin service/driver UIDs and a
   dedicated IPC-only group. Driver must not be able to become the service
   UID or root (including via sudo/launchd). No reuse of the operator's
   admin account as untrusted driver. No account creation is authorized here.
2. Use a dedicated scratch directory outside live state, with all components
   pinned by the operator. Provision service-owned 0700 state root;
   0600 OFFLINE-MANHATTAN marker containing manhattan-r0-offline-v1 plus
   newline; 0600 raw random 32-byte ledger.key; 0600 fresh ledger.sqlite3.
   The IPC directory is separate, service-owned and group-traversable but
   not group/world-writable. Socket is 0660, dedicated IPC group. Review
   ACLs, ancestors, symlinks, sidecars, and code/config write access as the
   actual driver, not just mode bits. Do not share the state directory.
3. Trusted host starts code at exact reviewed commit and loads approved
   phase sources and grant; verifies compiled bytes with manifest.
   The IPC binding refuses mismatched serving commit, subject, digest or
   request bytes. There is no provisioner/launcher in this revision.
4. Run the driver in a separate process as actual driver UID with an
   explicit environment allowlist; no CAPT_STATE_KEY_B64, provider key,
   service keychain session, inherited service FD or shared admin channel.
   Do not infer isolation from a sanitized env alone.
5. From actual driver UID, prove kernel denial of read/write to the scratch
   database, key, sidecars, state directory, service code/config and
   scratch credential canaries, without printing secrets. Prove access
   denial to a service-owned disposable Keychain canary using the real
   security CLI under the driver's login context; do not query the live
   CAPT Keychain item or provider key. Validate ACLs and same-UID denial.
6. Positive witness: an enrolled distinct-UID client requests one previously
   attached synthetic probe and retrieves the matching authoritative receipt.
   A third/same UID is refused before any ledger append. Unauthorized grant,
   op, fields, callback or duplicate send cannot reach transport. Client
   timeout/disconnect is not proof of non-send. Restart and recovery must
   reconcile from the authoritative ledger; never resume a possible send.
7. Test with network disconnected; record environment, effective UID,
   exact commit, path modes/ACLs, negative access results and receipt hashes.
   Then teardown only the isolated resources after separate operator
   approval. No live credentials may be involved.

A hostile process with service UID, ledger key and code write access remains
able to forge history. P1a still needs independent operator approval proof.
The production boundary is OS process identity plus protected files and keys,
not IPC serialization, Python visibility, or the caller's promise.

## Current test limits

R6.6 tests exercise real RuntimeService and encrypted scratch disk store,
exact-body pipe dispatch through trusted internal command boundary, duplicate
and malformed request refusal, and kernel same-UID peer rejection via socket
pair. The AF_UNIX listener bind test is blocked by this task's host sandbox
(EPERM). A positive actual distinct-UID run, service/driver launcher and
Keychain-negative test are outstanding. Do not promote J16 to closed.
