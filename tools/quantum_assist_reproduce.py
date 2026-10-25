#!/usr/bin/env python3
"""Fresh Fission extraction or offline replay of the quantum-assist experiment."""

import argparse
import json
from pathlib import Path
import shutil
import sys
import time

import quantum_assist as qa

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "experiments/quantum/decompiler-assist"
CASES = ["qa_arithmetic", "qa_mask", "qa_shift"]


def sha(path):
    return qa.digest(Path(path).read_bytes())


def replay_hardware(base):
    from collections import Counter

    bundle = base / "capture/qa_arithmetic/ibm"
    receipt = json.loads((base / "hardware/receipt.json").read_text())
    result = json.loads((base / "hardware/result.json").read_text())
    manifest = json.loads((bundle / "manifest.json").read_text())
    problem = json.loads((bundle / "problem.json").read_text())
    if (
        receipt["state"] != "submitted"
        or receipt["submission_posts"] != 1
        or receipt["dry_run"] is not False
    ):
        raise ValueError("hardware receipt is not one real submission")
    if receipt["bundle_sha256"] != sha(bundle / "manifest.json") or receipt[
        "transpiled_qpy_sha256"
    ] != sha(base / "hardware/physical.qpy"):
        raise ValueError("hardware circuit/receipt binding differs")
    if (
        result["job_id"] != receipt["job_id"]
        or result["backend_device"] != receipt["backend"]
        or result["dry_run"] is not False
    ):
        raise ValueError("hardware provider identity differs")
    if (
        qa.digest(qa.encode(problem)) != result["problem_sha256"]
        or result["problem_sha256"] != manifest["problem_sha256"]
    ):
        raise ValueError("hardware problem binding differs")
    shots = result["packed_shots"]
    width = (shots["num_bits"] + 7) // 8
    raw = bytes.fromhex(shots["packed_hex"])
    if (
        shots["num_bits"] != len(problem["values"])
        or shots["num_shots"] != manifest["shots"]
        or shots["array_shape"] != [manifest["shots"], width]
        or len(raw) != manifest["shots"] * width
    ):
        raise ValueError("hardware shot array differs")
    counts = dict(
        Counter(
            int.from_bytes(raw[i : i + width], "big") for i in range(0, len(raw), width)
        )
    )
    replay = qa.summarize_samples(problem, counts, "ibm-qpu")
    for key, value in replay.items():
        if json.loads(json.dumps(value)) != result[key]:
            raise ValueError("hardware counts/candidate replay differs: " + key)
    return {
        "job_id": result["job_id"],
        "backend": result["backend_device"],
        "shots": result["shots"],
        "valid_shots": result["valid_shots"],
        "best_energy": result["best_energy"],
        "qpu_charge_seconds": result["metrics"]["usage"]["qpu_charge_time_seconds"],
        "hardware_reexecuted": False,
        "network_requests": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--sdk-python", type=Path)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--fission-root", type=Path)
    parser.add_argument("--forge-root", type=Path)
    parser.add_argument("--cc", default="clang")
    parser.add_argument("--nm", default="llvm-nm")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        raise ValueError("output directory exists")
    if args.fresh and (not args.fission_root or not args.forge_root):
        raise ValueError("fresh mode requires Fission and Forge roots")
    if not args.fresh:
        lock = json.loads((FIXTURE / "capture.lock.json").read_text())
        for name, expected in lock["files"].items():
            path = FIXTURE / name
            if (
                not path.resolve().is_relative_to(FIXTURE.resolve())
                or sha(path) != expected
            ):
                raise ValueError("frozen capture mismatch: " + name)
    output.mkdir(parents=True)
    metadata = {
        "mode": "fresh-existing-Fission-cli"
        if args.fresh
        else "offline-frozen-SSA-replay",
        "hardware_submitted": False,
        "network_requests_by_solver": 0,
        "source_labels_read_by_solver": False,
        "dwarf_read_by_solver": False,
        "decbench": {"evaluated": False, "before": None, "after": None, "delta": None},
        "cases": [],
    }
    if args.fresh:
        fission = args.fission_root.resolve()
        forge = args.forge_root.resolve()
        binary = output / "functions.elf"
        command = [
            args.cc,
            "--target=x86_64-unknown-linux-gnu",
            "-O1",
            "-g0",
            "-ffreestanding",
            "-fno-inline",
            "-nostdlib",
            "-fuse-ld=lld",
            "-Wl,-e,qa_arithmetic",
            "-Wl,--build-id=none",
            FIXTURE / "functions.c",
            "-o",
            binary,
        ]
        qa.run(command)
        symbols = {}
        for line in (
            qa.run([args.nm, "--defined-only", "--format=posix", binary])
            .decode()
            .splitlines()
        ):
            fields = line.split()
            if len(fields) >= 3:
                symbols[fields[0]] = "0x" + fields[2]
        metadata.update(
            compiler=qa.run([args.cc, "--version"]).decode().splitlines()[0],
            compiler_arguments=[str(x) for x in command[1:]],
            source_sha256=sha(FIXTURE / "functions.c"),
            binary_sha256=sha(binary),
            forge_commit=qa.run(["git", "-C", forge, "rev-parse", "HEAD"])
            .decode()
            .strip(),
        )
    for name in CASES:
        started = time.perf_counter()
        folder = output / name
        try:
            if args.fresh:
                qa.run(
                    [
                        sys.executable,
                        ROOT / "tools/quantum_assist.py",
                        "prepare",
                        "--fission-root",
                        fission,
                        "--forge",
                        forge / "target/release/forge",
                        "--binary",
                        binary,
                        "--address",
                        symbols[name],
                        "--profile",
                        forge / "configs/lifter/fission-x86_64.json",
                        "--bytes",
                        8,
                        "--output",
                        folder,
                    ]
                )
            else:
                captured = FIXTURE / "capture" / name
                prompt = (captured / "ssa/prompt.txt").read_text()
                p = qa.extract_problem(prompt, 8)
                if qa.encode(p) != qa.encode(
                    json.loads((captured / "problem.json").read_text())
                ):
                    raise ValueError("extracted problem differs from frozen capture")
                folder.mkdir()
                shutil.copytree(captured / "ssa", folder / "ssa")
                shutil.copyfile(captured / "raw.json", folder / "raw.json")
                shutil.copyfile(captured / "origin.json", folder / "origin.json")
                qa.write(folder / "problem.json", p)
            problem = json.loads((folder / "problem.json").read_text())
            solution = qa.solve(problem)
            qa.write(folder / "solution.json", solution)
            if not args.fresh:
                expected = json.loads(
                    (FIXTURE / "capture" / name / "solution.json").read_text()
                )
                for key in ["simulator", "random"]:
                    if json.loads(json.dumps(solution[key])) != expected[key]:
                        raise ValueError("deterministic sample comparison differs")
                if solution["exact"]["best_energy"] != expected["exact"]["best_energy"]:
                    raise ValueError("exact objective differs")
            circuit_check = None
            if args.sdk_python:
                qa.run(
                    [
                        args.sdk_python.absolute(),
                        ROOT / "tools/quantum_assist_ibm.py",
                        "prepare",
                        "--directory",
                        folder,
                        "--solution",
                        folder / "solution.json",
                        "--output",
                        folder / "ibm",
                    ]
                )
                circuit_check = json.loads((folder / "ibm/manifest.json").read_text())
            metadata["cases"].append(
                {
                    "id": name,
                    "status": "passed",
                    "binary_decisions": len(problem["values"]),
                    "interference_edges": len(problem["interference"]),
                    "affinities": len(problem["affinities"]),
                    "problem_sha256": solution["problem_sha256"],
                    "fission_origin": json.loads((folder / "origin.json").read_text()),
                    "exact": solution["exact"],
                    "qaoa": {
                        k: v
                        for k, v in solution["qaoa"].items()
                        if k != "probabilities"
                    },
                    "simulator": {
                        k: v
                        for k, v in solution["simulator"].items()
                        if k not in ["counts", "slots"]
                    },
                    "random": {
                        k: v
                        for k, v in solution["random"].items()
                        if k not in ["counts", "slots"]
                    },
                    "sdk_circuit_check": circuit_check,
                    "wall_seconds": time.perf_counter() - started,
                }
            )
        except Exception as error:
            metadata["cases"].append(
                {
                    "id": name,
                    "status": "failed",
                    "reason": str(error),
                    "wall_seconds": time.perf_counter() - started,
                }
            )
    metadata["attempted"] = len(CASES)
    metadata["passed"] = sum(r["status"] == "passed" for r in metadata["cases"])
    metadata["status"] = (
        "passed" if metadata["passed"] == metadata["attempted"] else "failed"
    )
    metadata["limits"] = [
        "three authored ELF fixtures; not a real-project decompiler quality benchmark",
        "one tiny two-slot conflict graph and two edgeless negative controls",
        "exactly tuned classical statevector; no QPU speedup claimed",
        "candidate def-use preservation only; no source output rewritten or behavior improvement established",
        "fresh Fission lifting occurs only with --fresh; offline replay does not relift",
        "no current hardware execution or DecBench score",
    ]
    if not args.fresh:
        metadata["captured_hardware_replay"] = replay_hardware(FIXTURE)
    qa.write(output / "report.json", metadata)
    print(
        f"{metadata['status']}: {metadata['passed']}/{metadata['attempted']} extraction/solver cases; QPU submitted=false; DecBench evaluated=false"
    )
    if metadata["status"] != "passed":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
