# Existing Fission → external QPU solver: first allocation experiment

**2026-10-25. One real IBM job completed. DecBench was not evaluated.**

The existing product Fission CLI exports raw P-code. Forge's existing typed SSA
serializer supplies a derived straight-line view. The external Python worker
builds a small two-slot allocation problem from anonymous temporary lifetimes,
solves it classically or with a quantum circuit, then checks every def-use
identity. Normal product decompilation does not contact IBM or apply these plans.
There is no QPU decompiler, FSL/FIR migration, new CPU decoder/semantics engine,
C rewrite, source-type recovery or Fission-core dependency in this experiment.

## Actual hardware result

One non-dry-run SamplerV2 job, `dbemjlom94ac738s42pg`, completed on `ibm_fez`.
The provider reports 2026-10-25 02:30:47.965780 UTC creation and
02:30:59.954764 UTC completion. The observer recorded exactly one submission
POST. There was one PUB, six logical qubits, 1,024 shots and a requested
60-second execution limit. The verified free Open Plan went from 2/600 seconds
to 4/600 seconds used; reported QPU charge time is **2 seconds**. No paid plan,
session, automatic retry, twirling or dynamical decoupling was used.

| Backend | Feasible samples / 1,024 | Best constraint cost |
|---|---:|---:|
| Uniform random, fixed seed | 250 (24.41%) | 0 |
| Exact classical statevector QAOA sampling | 1,024 (100%) | 0 |
| IBM physical QPU | **949 (92.68%)** | **0** |

Classical enumeration also finds cost zero, taking about 0.159 ms in this local
run. The local 16-point classical QAOA tuning grid takes about 3.26 ms. Provider
creation-to-completion is about 12 seconds, excluding local authentication,
transpilation and other client work. These are differently scoped observations,
not a controlled throughput benchmark. **No quantum speed or solution-quality
advantage was demonstrated.**

There are only 64 assignments, 16 feasible; the graph has two interference edges
and no soft affinities. Every feasible assignment is optimal. This is an easy
constraint-satisfaction/connection test, not evidence that a QPU can recover
missing semantic information or improve a decompiler metric. The two additional
software cases are edgeless negative controls (two/four logical qubits); they
were not submitted to hardware. No failed shots were removed from the reported
hardware denominator; the verifier rejects 75 infeasible samples before choosing
a candidate. Best mask 20 is the same as the classical tie-breaking result.

## Data and model

The three authored unsigned-C fixtures in `functions.c` were compiled by Clang
22.1.8 at O1, `-g0`, into the retained ELF. Existing Fission
`f714ffdf656fbc25993a4e6ffb038bb851ac6ba5` performed fresh raw-P-code lifting.
Forge `97e284ff40fe1af3954fd62f6f230a1e4f252f4b` performed its existing
`pcode-plus-ssa-v0` conversion. No model weights, training data or source labels
were read by the solver. Symbols locate the requested spans; optimization input
contains only SSA IDs, widths, def/use positions and edges. DWARF is not used.
The extraction records bind CLI/Forge/SLA/profile/binary hashes.

Each binary decision selects slot zero or one for one anonymous temporary of
the chosen byte width. Entry values and annotated architectural register writes
are excluded from coalescing. A temporary is live before a statement if its
value is needed there or later, and live afterward if needed later. RHS reads
precede the destination write, so a dead operand can share its destination slot.
All other widths and architectural state remain separate; effect/operation order
is retained. Unsupported control flow, undefined uses, oversized cohorts and
infeasible two-slot graphs refuse without truncation.

Interference contributes a penalty for equal slot choices. Optional copy/storage
affinities contribute a unit penalty for differing choices; in these captured
cohorts no affinities exist. Hard penalty is one larger than the sum of soft
penalties. QUBO → Ising → H/phase/RX circuit mapping is independently compared
with Qiskit's statevector. Maximum probability discrepancy over these three
cases is 5.56e-17. One QAOA layer and a fixed 16-point angle grid are used.
**Angles are tuned using complete classical simulation before submission.**
This substantially limits any inference about scaling or quantum advantage.

Every proposed mask is checked by replaying definition *identities* in its slot
storage: each use must still read its original SSA definition. This is an
allocation check, not a new instruction interpreter or whole-binary proof.

## Practical interface

The main product remains usable through an optional script boundary:

```
existing fission_cli raw-pcode → existing Forge pcode-compile
    → problem.json → exact / QAOA / IBM sampler → checked allocation candidate
```

```sh
python3 tools/quantum_assist.py prepare \
  --fission-root /path/to/Fission --forge /path/to/forge/target/release/forge \
  --profile /path/to/forge/configs/lifter/fission-x86_64.json \
  --binary input.elf --address 0xADDRESS --bytes 8 --output NEW_DIRECTORY
python3 tools/quantum_assist.py solve \
  --problem NEW_DIRECTORY/problem.json --output NEW_DIRECTORY/solution.json
python3 tools/quantum_assist.py verify \
  --problem NEW_DIRECTORY/problem.json --mask MASK
```

A caller-provided profile must bind the actual Fission revision and SLA. This
first adapter requires a release `fission_cli`, or explicit `--fission-cli`.
Candidates do not enter the existing variable merge pass automatically.

The SDK is isolated from Fission core. Existing tested versions are Qiskit 2.6.0
and qiskit-ibm-runtime 0.50.0; the existing pinned environment is described in
`../ibm-hardware-bell-xx/sdk-requirements.lock.txt`. SamplerV2 is deprecated in
that SDK but worked in this execution; the worker is version-bounded.

```sh
/path/to/sdk-python tools/quantum_assist_ibm.py prepare \
  --directory NEW_DIRECTORY --solution NEW_DIRECTORY/solution.json \
  --output NEW_IBM_BUNDLE
# Explicit network operation; one free-plan submission, no automatic retry.
/path/to/sdk-python tools/quantum_assist_ibm.py submit \
  --bundle NEW_IBM_BUNDLE --receipt NEW_RECEIPT.json --prompt
/path/to/sdk-python tools/quantum_assist_ibm.py collect \
  --bundle NEW_IBM_BUNDLE --receipt NEW_RECEIPT.json \
  --output NEW_OBSERVATION.json --prompt
```

Credentials can instead come from `IQP_API_TOKEN` / `IBM_QUANTUM_CRN`, or an
owner-only JSON file selected with `--credentials-file` containing `api_key` and
`crn`. Never commit it. `--prompt` does not save credentials. Earlier sessions
used temporary getpass input; this execution reused the human-provided credential
without creating a saved SDK account. Submission receipts are exclusive and
written before POST; uncertain outcomes require inspecting IBM workloads before
any new submission. Collection never submits a job.

The worker verifies free plan/allowance, logical QPY binding, physical QPY hash,
actual SDK PUB/shot/cost envelope and a single POST. Runtime enforcement and
usage are provider-reported. SDK/client-side checks are not hardware attestation.

## Reproduction and retained evidence

`capture/` preserves actual raw P-code, SSA, solver problems, sampled counts and
logical QPY. `hardware/` preserves the single receipt, transpiled QPY, SDK result
histogram, packed ordered shots, usage and timestamps. The exact HTTP request
body was not retained; its observed hash is in the receipt. No API key, bearer
token, full account CRN or saved account configuration is published.

```sh
python3 tools/quantum_assist_reproduce.py \
  --sdk-python /path/to/sdk-python --output artifacts/assist-replay
# Optional fresh compile/lift rather than frozen-SSA replay:
python3 tools/quantum_assist_reproduce.py --fresh \
  --fission-root /path/to/Fission --forge-root /path/to/fission-forge \
  --cc /path/to/clang --sdk-python /path/to/sdk-python \
  --output artifacts/assist-fresh
```

Local validation: 94 Python tests ran with 7 optional-environment skips in the
standard environment; all 14 solver/SDK tests passed in the isolated SDK
environment. Fresh extraction and offline replay both passed 3/3 cases.

Offline replay regenerates QUBO costs/circuit probabilities and independently
decodes all 1,024 archived hardware shots. It makes no IBM requests and does not
repeat hardware execution. CI uses this mode; fresh extraction is a separate
local observation. `capture.lock.json` binds all retained inputs/evidence.

## What this says about DecBench

No source output was rewritten, no benchmark target or golden label was used,
and no DecBench score was computed. Before/after/delta remain null. The result
establishes a usable optional solver boundary and rejects a speed-advantage
claim for this tiny instance. Moving toward quality requires a real recovery
ambiguity, an independently verified candidate application, classical baselines,
and a frozen development/evaluation split before scoring. Lower QUBO energy or
fewer temporary slots alone cannot establish decompilation correctness.


[Linux offline CI job 121055240900](https://github.com/fission-systems/fission-research/actions/runs/40155274362/job/121055240900)
passed at `111943385ec0736467897843fdc16a12831fd156`, replaying all three
captured problems, independent SDK circuits and all hardware shots with no new
QPU submission. The initial Linux revision ran 13 SDK tests; a subsequent local
regression adds a dead-definition overwrite check (14 SDK tests). Dead temporary
writes must interfere with every value live afterward, even when the new value
has no uses. None of the frozen cohorts has a dead selected definition, so this
correction changes no captured QUBO, probability, sample count or hardware result.
SDK instance identity is also checked explicitly before each free-plan admission.
The parsed Linux report and job metadata are retained alongside the local data.
This confirms that job, not the entire multi-job research workflow.
