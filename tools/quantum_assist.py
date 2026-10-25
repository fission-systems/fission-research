#!/usr/bin/env python3
"""Experimental external solver for a two-slot SSA allocation problem.

No CPU instruction semantics, source labels, DWARF or benchmark goldens are read.
The returned plan is an analysis candidate, never an automatic decompiler patch.
"""

import argparse
import cmath
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import re
import subprocess
import time

SCHEMA = "fission.quantum-assist.two-slot.v1"
MAX_VALUES = 12


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def write(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + "\n")


def run(command, env=None):
    result = subprocess.run(
        list(map(str, command)), capture_output=True, timeout=180, env=env
    )
    if result.returncode:
        raise ValueError(
            f"tool failed: {Path(str(command[0])).name}: "
            + result.stderr.decode(errors="replace")[-2000:]
        )
    return result.stdout


def parse_prompt(prompt):
    if len(prompt.encode()) > 1_000_000 or not prompt.startswith("pcode-plus-ssa-v0 "):
        raise ValueError("only bounded Forge straight-line v0 SSA admitted")
    definitions, statements = {}, []
    for line in prompt.splitlines()[1:]:
        if line == "block0 effect0" or re.fullmatch(r"insn\d+", line):
            continue
        found = re.fullmatch(r"%(\d+):([1-9]|1[0-6])=(.+)", line)
        output = int(found[1]) if found else None
        rhs = found[3] if found else line
        uses = [int(x) for x in re.findall(r"%(\d+)", rhs)]
        if any(x not in definitions for x in uses):
            raise ValueError("undefined or non-dominating SSA use")
        if output is not None:
            if output in definitions:
                raise ValueError("duplicate SSA definition")
            definitions[output] = {
                "id": output,
                "bytes": int(found[2]),
                "definition": len(statements),
                "last_use": len(statements),
                "register": (
                    re.search(r" @r([0-9a-f]+)$", rhs).group(1)
                    if re.search(r" @r([0-9a-f]+)$", rhs)
                    else None
                ),
                "entry": rhs.startswith("livein("),
                "copy": uses[0] if re.match(r"Copy\(%\d+\)", rhs) else None,
            }
        elif not line.startswith("Return(") and not line.startswith("Store("):
            raise ValueError("unexpected SSA statement/control")
        for value in uses:
            definitions[value]["last_use"] = len(statements)
        statements.append({"output": output, "uses": uses})
    if not statements or not prompt.splitlines()[-1].startswith("Return("):
        raise ValueError("terminal return required")
    return definitions, statements


def extract_problem(prompt, width=8):
    definitions, statements = parse_prompt(prompt)
    selected = [
        v
        for v in definitions.values()
        if v["bytes"] == width and v["register"] is None and not v["entry"]
    ]
    if not 1 <= len(selected) <= MAX_VALUES:
        raise ValueError(
            "selected width cohort must contain 1..12 values; no truncation"
        )
    ids = [v["id"] for v in selected]
    conflicts = set()
    for position in range(len(statements)):
        # RHS reads precede the destination write. A dead input may share the
        # destination's slot, but simultaneously live values may never share it.
        before = [
            v["id"] for v in selected if v["definition"] < position <= v["last_use"]
        ]
        after = [
            v["id"]
            for v in selected
            if v["definition"] <= position < v["last_use"]
            or v["definition"] == position
        ]
        # Even a dead output writes its slot and must not clobber live values.
        for live in (before, after):
            conflicts.update(
                tuple(sorted(pair)) for pair in itertools.combinations(live, 2)
            )
    affinities = set()
    previous_register = {}
    for value in selected:
        if value["copy"] in ids:
            affinities.add(tuple(sorted((value["id"], value["copy"]))))
        register = value["register"]
        if register is not None:
            if register in previous_register:
                affinities.add(
                    tuple(sorted((previous_register[register], value["id"])))
                )
            previous_register[register] = value["id"]
    affinities -= conflicts
    problem = {
        "schema": SCHEMA,
        "width_bytes": width,
        "values": selected,
        "statements": statements,
        "interference": [list(x) for x in sorted(conflicts)],
        "affinities": [list(x) for x in sorted(affinities)],
        "penalty": len(affinities) + 1,
        "prompt_sha256": digest(prompt.encode()),
        "scope": "anonymous temporary two-slot bitvector allocation; architectural/entry values fixed; not source variable/type recovery",
    }
    validate_problem(problem)
    return problem


def validate_problem(p):
    if p.get("schema") != SCHEMA or p.get("width_bytes") not in [1, 2, 4, 8, 16]:
        raise ValueError("unknown problem schema/width")
    values = p["values"]
    ids = [v["id"] for v in values]
    if not 1 <= len(ids) <= MAX_VALUES or len(set(ids)) != len(ids):
        raise ValueError("invalid variable count/identity")
    if p["penalty"] != len(p["affinities"]) + 1 or len(p["statements"]) > 8192:
        raise ValueError("invalid penalty/statements")
    for v in values:
        if v["bytes"] != p["width_bytes"] or not 0 <= v["definition"] <= v[
            "last_use"
        ] < len(p["statements"]):
            raise ValueError("invalid live interval")
    for collection in [p["interference"], p["affinities"]]:
        if len({tuple(e) for e in collection}) != len(collection):
            raise ValueError("duplicate edge")
        for edge in collection:
            if len(edge) != 2 or edge[0] >= edge[1] or any(v not in ids for v in edge):
                raise ValueError("invalid graph edge")
    # Recompute live intervals and conflicts rather than trusting solver input.
    selected = set(ids)
    last = {v["id"]: v["definition"] for v in values}
    seen = set()
    actual_defs = {}
    for i, statement in enumerate(p["statements"]):
        for ref in statement["uses"]:
            if ref not in seen:
                raise ValueError("invalid def-use stream")
            if ref in selected:
                last[ref] = i
        out = statement["output"]
        if out is not None:
            if out in seen:
                raise ValueError("duplicate definition")
            seen.add(out)
            actual_defs[out] = i
    for v in values:
        if (
            actual_defs.get(v["id"]) != v["definition"]
            or last[v["id"]] != v["last_use"]
        ):
            raise ValueError("forged interval")
    expected = set()
    for i in range(len(p["statements"])):
        for live in (
            [v["id"] for v in values if v["definition"] < i <= v["last_use"]],
            [
                v["id"]
                for v in values
                if v["definition"] <= i < v["last_use"] or v["definition"] == i
            ],
        ):
            expected.update(tuple(sorted(e)) for e in itertools.combinations(live, 2))
    if expected != {tuple(e) for e in p["interference"]}:
        raise ValueError("forged interference graph")


def assignment(p, mask):
    return {v["id"]: (mask >> i) & 1 for i, v in enumerate(p["values"])}


def verify(p, mask):
    validate_problem(p)
    return _verify_plan(p, mask)


def _verify_plan(p, mask):
    if type(mask) is not int or not 0 <= mask < (1 << len(p["values"])):
        return False
    slots = assignment(p, mask)
    storage = {}
    for statement in p["statements"]:
        for ref in statement["uses"]:
            if ref in slots and storage.get(slots[ref]) != ref:
                return False
        out = statement["output"]
        if out in slots:
            storage[slots[out]] = out
    return all(slots[a] != slots[b] for a, b in p["interference"])


def energy(p, mask):
    slots = assignment(p, mask)
    return p["penalty"] * sum(slots[a] == slots[b] for a, b in p["interference"]) + sum(
        slots[a] != slots[b] for a, b in p["affinities"]
    )


def qubo(p):
    n = len(p["values"])
    index = {v["id"]: i for i, v in enumerate(p["values"])}
    constant = 0
    linear = [0] * n
    quadratic = {}
    for edges, weight, equality in [
        (p["interference"], p["penalty"], True),
        (p["affinities"], 1, False),
    ]:
        for a, b in edges:
            i, j = sorted((index[a], index[b]))
            sign = 1 if equality else -1
            if equality:
                constant += weight
            linear[i] -= sign * weight
            linear[j] -= sign * weight
            quadratic[i, j] = quadratic.get((i, j), 0) + 2 * sign * weight
    return constant, linear, quadratic


def statevector(p, gamma, beta):
    n = len(p["values"])
    size = 1 << n
    scale = max(1, p["penalty"] * len(p["interference"]) + len(p["affinities"]))
    state = [
        cmath.exp(-1j * gamma * energy(p, x) / scale) / math.sqrt(size)
        for x in range(size)
    ]
    c, s = math.cos(beta), -1j * math.sin(beta)
    for bit in range(n):
        step = 1 << bit
        for start in range(0, size, step * 2):
            for k in range(start, start + step):
                a, b = state[k], state[k + step]
                state[k] = c * a + s * b
                state[k + step] = s * a + c * b
    return [abs(a) ** 2 for a in state]


def summarize_samples(p, counts, label):
    validate_problem(p)
    if not counts or any(
        type(k) is not int or type(v) is not int or v <= 0 for k, v in counts.items()
    ):
        raise ValueError("invalid sample counts")
    if any(not 0 <= mask < (1 << len(p["values"])) for mask in counts):
        raise ValueError("sample exceeds declared qubit width")
    candidates = []
    valid_shots = 0
    for mask, count in counts.items():
        if _verify_plan(p, mask):
            valid_shots += count
            candidates.append(mask)
    best = min(candidates, key=lambda x: (energy(p, x), x)) if candidates else None
    return {
        "backend": label,
        "shots": sum(counts.values()),
        "valid_shots": valid_shots,
        "valid_fraction": valid_shots / sum(counts.values()),
        "best_mask": best,
        "best_energy": energy(p, best) if best is not None else None,
        "verified": best is not None,
        "slots": assignment(p, best) if best is not None else None,
        "counts": {str(k): v for k, v in sorted(counts.items())},
    }


def solve(p, shots=1024, seed=2510):
    validate_problem(p)
    if not 1 <= shots <= 4096:
        raise ValueError("shots must be 1..4096")
    started = time.perf_counter()
    feasible = [x for x in range(1 << len(p["values"])) if _verify_plan(p, x)]
    if not feasible:
        raise ValueError("two-slot cohort is infeasible; no allocation emitted")
    exact = min(feasible, key=lambda x: (energy(p, x), x))
    exact_seconds = time.perf_counter() - started
    parameters = [
        (math.pi * g / 4, math.pi * b / 16) for g in [1, 2, 4, 8] for b in [1, 2, 4, 6]
    ]
    chosen = None
    started = time.perf_counter()
    for gamma, beta in parameters:
        probabilities = statevector(p, gamma, beta)
        expected = sum(prob * energy(p, x) for x, prob in enumerate(probabilities))
        if chosen is None or expected < chosen[0]:
            chosen = expected, gamma, beta, probabilities
    _, gamma, beta, probabilities = chosen
    rng = random.Random(seed)
    draws = rng.choices(range(len(probabilities)), weights=probabilities, k=shots)
    counts = {x: draws.count(x) for x in set(draws)}
    rng = random.Random(seed)
    random_draws = [rng.randrange(len(probabilities)) for _ in range(shots)]
    random_counts = {x: random_draws.count(x) for x in set(random_draws)}
    return {
        "schema": "fission.quantum-assist.solution.v1",
        "problem_sha256": digest(encode(p)),
        "exact": {
            "best_mask": exact,
            "best_energy": energy(p, exact),
            "feasible_assignments": len(feasible),
            "seconds": exact_seconds,
        },
        "qaoa": {
            "layers": 1,
            "gamma": gamma,
            "beta": beta,
            "normalization": max(
                1, p["penalty"] * len(p["interference"]) + len(p["affinities"])
            ),
            "parameter_selection": "fixed 16-point grid using exact classical statevector expectation; no QPU speedup claimed",
            "seconds_including_grid": time.perf_counter() - started,
            "probabilities": probabilities,
        },
        "simulator": summarize_samples(p, counts, "stdlib-statevector-qaoa"),
        "random": summarize_samples(p, random_counts, "uniform-random"),
        "shots": shots,
        "seed": seed,
        "limits": [
            "slot allocation candidate only; no source type inference or production rewrite",
            "classically tuned small circuit; not quantum advantage",
            "DecBench not evaluated; semantic/metric improvement not established",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser(
        "prepare", help="existing Fission raw-pcode -> Forge SSA -> solver problem"
    )
    for option in ["fission-root", "forge", "binary", "address", "profile", "output"]:
        prepare.add_argument("--" + option, required=True)
    prepare.add_argument("--fission-cli")
    prepare.add_argument("--bytes", type=int, default=8)
    solve_cmd = commands.add_parser("solve")
    solve_cmd.add_argument("--problem", required=True)
    solve_cmd.add_argument("--output", required=True)
    solve_cmd.add_argument("--shots", type=int, default=1024)
    verify_cmd = commands.add_parser("verify")
    verify_cmd.add_argument("--problem", required=True)
    verify_cmd.add_argument("--mask", type=int, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        import os

        root = Path(args.fission_root).resolve()
        cli = (
            Path(args.fission_cli).resolve()
            if args.fission_cli
            else root / "target/release/fission_cli"
        )
        profile = json.loads(Path(args.profile).read_text())
        revision = run(["git", "-C", root, "rev-parse", "HEAD"]).decode().strip()
        sla = root / "utils/sleigh-specs/compiled/x86/x86-64.sla"
        if profile["fission_commit"] != revision or profile["sla_sha256"] != digest(
            sla.read_bytes()
        ):
            raise ValueError("profile does not bind this Fission revision/SLA")
        if run(
            ["git", "-C", root, "status", "--porcelain", "--untracked-files=no"]
        ).strip():
            raise ValueError("tracked Fission changes refuse")
        output = Path(args.output).resolve()
        if output.exists():
            raise ValueError("output already exists")
        env = dict(
            os.environ,
            FISSION_SLEIGH_SPEC_DIR=str(root / "utils/sleigh-specs"),
            FISSION_GHIDRA_DATA_DIR=str(root / "utils/ghidra-data"),
        )
        raw = run(
            [
                cli,
                "--resource-root",
                root / "utils",
                "raw-pcode",
                Path(args.binary).resolve(),
                "--addr",
                args.address,
                "--language",
                profile["language"],
                "--no-db",
                "--json",
            ],
            env,
        )
        # Work in a temporary directory so admission failures publish no bundle.
        import tempfile
        import shutil

        with tempfile.TemporaryDirectory(prefix="fission-qassist-") as temp:
            temp = Path(temp)
            (temp / "raw.json").write_bytes(raw)
            run(
                [
                    Path(args.forge).resolve(),
                    "pcode-compile",
                    "--raw",
                    temp / "raw.json",
                    "--profile",
                    Path(args.profile).resolve(),
                    "--output",
                    temp / "ssa",
                ]
            )
            prompt = (temp / "ssa/prompt.txt").read_text()
            problem = extract_problem(prompt, args.bytes)
            solve(
                problem, shots=1
            )  # Refuse infeasible two-slot cohorts before publication.
            write(temp / "problem.json", problem)
            write(
                temp / "origin.json",
                {
                    "fission_commit": revision,
                    "fission_cli_sha256": digest(cli.read_bytes()),
                    "forge_sha256": digest(Path(args.forge).read_bytes()),
                    "binary_sha256": digest(Path(args.binary).read_bytes()),
                    "address": args.address,
                    "raw_sha256": digest(raw),
                    "profile_sha256": digest(Path(args.profile).read_bytes()),
                    "source_labels_read": False,
                    "dwarf_read_by_solver": False,
                },
            )
            shutil.copytree(temp, output)
        print(f"prepared {len(problem['values'])} binary decisions from Fission SSA")
    elif args.command == "solve":
        p = json.loads(Path(args.problem).read_text())
        write(args.output, solve(p, args.shots))
        print("solved and independently checked allocation candidates")
    else:
        p = json.loads(Path(args.problem).read_text())
        if not verify(p, args.mask):
            raise ValueError("allocation violates original def-use identities")
        print(
            "verified def-use identity preservation; no semantic or DecBench score claim"
        )


if __name__ == "__main__":
    main()
