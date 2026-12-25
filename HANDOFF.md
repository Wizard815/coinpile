# Handoff: coinpile

For any model or person picking this repo up without the earlier chats. Written 2026-12-24. Code and docs in this repo win over this page when they differ.

Coinpile is the money dashboard on top of Firefly III.

## Read first
- `README.md` and `docs/`.
- Handoff share: `memory/money.md`, `threads/rewards-and-money.md`.

## Where things stand
- Firefly III is the source of truth. Coinpile writes back only through its switches.
- PR 3 and branch `moneyandpoints` (2026-12-25: `rewards` plus the newest `main`): a look-only money page for one wall tablet, opened by FAITH with a one-use ticket. Not deployed. Wizard wants it kept out of main.

## Next steps
- Deploy the look-only page with FAITH's `moneyandpoints` branch when Wizard asks. The steps are in the rewards note.
- Fix FAITH's key, which Coinpile has refused since about 2026-12-21.

## Build and check
- `npm ci && npm test` (see `package.json`).

## Don't
- Don't show money on the family tablet.
- Don't add anything that can move money.
- Don't send money data to Overseer's training sets or shared chat rooms.
- Don't put addresses, hostnames, logins, people's names or keys in this repo. Secrets live in environment files on the servers; docs name the variable only.
- Don't deploy, restart or change live settings without Wizard's OK. Tag the running image first so there is a way back.

## The rest of the notes
The full handoff (all systems, live paths, per-topic notes, project memory) is on the homelab NAS share: `HomeLab/handoff/START-HERE.md`. It isn't in this repo because it holds private details.
