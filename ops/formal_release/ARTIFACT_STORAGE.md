# Release artifact storage

Hook releases use the self-hosted artifact receiver. GitHub remains the authority
for repository, workflow, commit, run, attempt and successful jobs; changing the
archive location never turns a failed or skipped check into a passing check.

- `artifact_store.api` is the shared artifact API for source/tool evidence,
  original packages, signing and native installation acceptance. Existing GitHub
  artifacts remain readable. Duplicate names are rejected by consumers.
- Uploads bind run, attempt, commit, name, size and SHA-256. The receiver recomputes
  the hash before sealing. Existing artifacts cannot be overwritten or deleted
  through this credential. Interrupted uploads are not listed as completed.
- Exact `CheJinWorkerClient_Vx.y.z` archives use a 45-minute transfer budget in
  both directions. Reports, metadata and other archive names retain 15 minutes.
  The shared name-based policy does not relax hashes, size bounds or receipts.
  A failed hosted build upload does not preserve its runner workspace; do not
  claim that a truncated server upload is a reusable sealed package.
- Use the dedicated `chejin-evidence` SSH account with a root-owned forced
  command, `restrict`, no forwarding, no interactive shell and no production or
  Docker permissions. Pin the SSH host key in `CHEJIN_EVIDENCE_SSH_SECRET`.
- GitHub Actions injects that Secret only into the two release workflows. Its
  `SECRET` suffix causes existing EXE-test environment filters to remove it from
  launched clients. Never print the credential or include it in reports.
- Report filenames and ZIP layout match the original consumers. Archive SHA-256,
  signed inner package hash, source input fingerprints and all installation gates
  remain mandatory. An unavailable receiver fails closed.
- The receiver reserves 2 GB of free space, caps each archive at 1.5 GB and has no
  deletion API. `retention-days` is retained as the workflow's minimum retention
  intent, not permission to delete reports referenced by subsequent releases.
  Operations cleans unreferenced archives separately; current and candidate
  releases and referenced evidence must be retained.
- OCR workflow uploads retain GitHub transport. No Worker or backend business
  code is changed by this transport adaptation.

Native Linux and Windows upload/download smoke tests must pass before use in a
formal build. Reuse unchanged business checks; review and test only the new
transport and its affected consumers. Reports are not published via the update
website; the artifact account can only list/read/append release archives.

## Large package read mirror

`CHEJIN_RELEASE_PACKAGE_MIRRORS` may map an exact sealed self-hosted package ID
(run, attempt, name and SHA-256) to a numeric GitHub Release asset ID. It accepts
only `CheJinWorkerClient_Vx.y.z` packages; reports continue to use the restricted
server store. This is a byte-for-byte read mirror, not a new build or release gate.

Operations must retain the original server archive and upload those exact bytes
to a draft Release asset named `<package-name>-<archive-sha256>.zip`, with its label
set to the original self-hosted ID. The reader pins this repository and verifies
asset identity, uploaded status, size, metadata digest and downloaded bytes.
Configured mirror failure is an error, not a silent fallback. GitHub build/job
identity and signature/native-upgrade checks still run against the sealed inputs.
No signing key, business data or diagnostic report belongs in a mirror asset.
