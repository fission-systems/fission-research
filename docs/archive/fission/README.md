# Fission research archive

Completed research records moved here from the Fission repository under
[ADR 0032](https://github.com/fission-systems/Fission/blob/main/docs/adr/0032-repository-layout-and-ownership-boundaries.md),
imported byte for byte from `fission-systems/Fission@6f55e5c85a300022d37ca141b32963d7b4569b59`. The only edit
afterwards: relative links into Fission now point at that commit.

| Path | What |
|---|---|
| [`proposals/`](proposals/) | design proposals and change notes dated before 2026-12-01 that no product source cites |
| [`validation/`](validation/) | measurement and review records that no current Fission file cites |

Proposals and validation records that Fission's code or current documents
still cite stayed in Fission (`docs/proposals/`, `docs/validation/`), as
did newer proposals. They are historical records: claims in them hold for the
commit they name, not for today's Fission.
