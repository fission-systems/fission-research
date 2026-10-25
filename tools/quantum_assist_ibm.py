#!/usr/bin/env python3
"""Optional Qiskit worker for quantum_assist; offline by default.

prepare verifies the independently built circuit; submit/collect are explicit,
free-Open-Plan-only operations. No SDK dependency is added to Fission core.
"""

import argparse
from contextlib import contextmanager
import getpass
import json
import logging
import math
import os
from pathlib import Path
import stat
from urllib.parse import urlparse

import quantum_assist as qa


def sha(path):
    return qa.digest(Path(path).read_bytes())


def circuit_for(problem, solution):
    from qiskit import QuantumCircuit

    if solution["problem_sha256"] != qa.digest(qa.encode(problem)):
        raise ValueError("solution/problem binding mismatch")
    qa.validate_problem(problem)
    _, linear, quadratic = qa.qubo(problem)
    gamma, beta = solution["qaoa"]["gamma"], solution["qaoa"]["beta"]
    scale = solution["qaoa"]["normalization"]
    if not all(math.isfinite(x) for x in [gamma, beta, scale]) or scale <= 0:
        raise ValueError("invalid circuit parameters")
    h = [-a / 2 for a in linear]
    for (i, j), b in quadratic.items():
        h[i] -= b / 4
        h[j] -= b / 4
    circuit = QuantumCircuit(len(linear))
    circuit.h(range(len(linear)))
    for i, value in enumerate(h):
        if value:
            circuit.rz(2 * gamma * value / scale, i)
    for (i, j), value in quadratic.items():
        if value:
            circuit.cx(i, j)
            circuit.rz(2 * gamma * (value / 4) / scale, j)
            circuit.cx(i, j)
    for i in range(len(linear)):
        circuit.rx(2 * beta, i)
    return circuit


def prepare(directory, solution_path, output):
    from qiskit import qpy
    from qiskit.quantum_info import Statevector
    import qiskit
    import qiskit_ibm_runtime

    directory = Path(directory)
    p = json.loads((directory / "problem.json").read_text())
    s = json.loads(Path(solution_path).read_text())
    circuit = circuit_for(p, s)
    actual = Statevector.from_instruction(circuit).probabilities().tolist()
    expected = qa.statevector(p, s["qaoa"]["gamma"], s["qaoa"]["beta"])
    difference = max(abs(a - b) for a, b in zip(actual, expected))
    if difference > 1e-10 or not math.isclose(sum(actual), 1, abs_tol=1e-10):
        raise ValueError("QUBO/statevector/circuit mapping mismatch")
    output = Path(output)
    output.mkdir()
    qa.write(output / "problem.json", p)
    qa.write(output / "solution.json", s)
    circuit.measure_all()
    with (output / "circuit.qpy").open("wb") as f:
        qpy.dump(circuit, f)
    manifest = {
        "schema": "fission.quantum-assist.ibm.v1",
        "files": {
            n: sha(output / n) for n in ["problem.json", "solution.json", "circuit.qpy"]
        },
        "problem_sha256": qa.digest(qa.encode(p)),
        "qubits": circuit.num_qubits,
        "shots": s["shots"],
        "max_execution_seconds": 60,
        "qiskit": qiskit.__version__,
        "qiskit_ibm_runtime": qiskit_ibm_runtime.__version__,
        "statevector_max_error": difference,
        "logical_operations": dict(circuit.count_ops()),
        "submitted": False,
        "dry_run_used": False,
        "scope": "candidate sampling; not a DecBench score or equivalence proof",
    }
    qa.write(output / "manifest.json", manifest)
    print(
        f"offline circuit verified: {circuit.num_qubits} qubits; probability error {difference:.3g}; no network requests"
    )


def load_bundle(path):
    from qiskit import qpy

    path = Path(path)
    m = json.loads((path / "manifest.json").read_text())
    if m.get("schema") != "fission.quantum-assist.ibm.v1":
        raise ValueError("unknown bundle")
    if set(m["files"]) != {"problem.json", "solution.json", "circuit.qpy"}:
        raise ValueError("unknown bundle files")
    for name, value in m["files"].items():
        if sha(path / name) != value:
            raise ValueError("bundle file hash mismatch")
    p = json.loads((path / "problem.json").read_text())
    s = json.loads((path / "solution.json").read_text())
    if (
        qa.digest(qa.encode(p)) != m["problem_sha256"]
        or s["problem_sha256"] != m["problem_sha256"]
    ):
        raise ValueError("problem binding mismatch")
    with (path / "circuit.qpy").open("rb") as f:
        circuits = qpy.load(f)
    if (
        len(circuits) != 1
        or circuits[0].num_qubits != len(p["values"])
        or m["qubits"] != len(p["values"])
    ):
        raise ValueError("circuit arity mismatch")
    # Decode and compare the actual uploaded QPY to the reconstructed logical circuit.
    expected = circuit_for(p, s)
    expected.measure_all()
    if circuits[0] != expected:
        raise ValueError("QPY circuit differs from bound problem")
    if not 1 <= m["shots"] <= 4096 or not 1 <= m["max_execution_seconds"] <= 60:
        raise ValueError("workload budget exceeds bounds")
    return m, p, circuits[0]


def admit_account(instances, crn, usage, seconds):
    selected = [i for i in instances if i.get("crn") == crn]
    if len(selected) != 1 or selected[0].get("plan") != "open":
        raise ValueError("explicit instance is not verified free Open Plan")
    limit = usage.get("usage_limit_seconds", usage.get("usage_allocation_seconds"))
    consumed = usage.get("usage_consumed_seconds")
    if any(
        type(x) not in (int, float) or not math.isfinite(x) or x < 0
        for x in [limit, consumed]
    ):
        raise ValueError("unknown usage allowance; refuse submission")
    if limit - consumed < seconds:
        raise ValueError("insufficient Open Plan allowance")
    return {
        "plan": "open",
        "limit_seconds": limit,
        "consumed_seconds": consumed,
        "remaining_seconds": limit - consumed,
    }


def connect(args):
    from qiskit_ibm_runtime import QiskitRuntimeService

    if args.credentials_file:
        p = Path(args.credentials_file)
        if p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError("credential file must be owner-only (chmod 600)")
        data = json.loads(p.read_text())
        key = data["api_key"]
        crn = data["crn"]
    else:
        key = os.environ.get("IQP_API_TOKEN") or os.environ.get("IBM_QUANTUM_API_KEY")
        crn = os.environ.get("IBM_QUANTUM_CRN")
        if args.prompt:
            key = key or getpass.getpass("IBM Cloud API key (not saved): ")
            crn = (
                crn
                or getpass.getpass("IBM Quantum Open Plan CRN (not saved): ").strip()
            )
    if not key or not crn:
        raise ValueError(
            "IBM credentials absent; use local environment, owner-only credential file, or --prompt"
        )
    logging.getLogger("qiskit_ibm_runtime").setLevel(logging.ERROR)
    service = QiskitRuntimeService(
        channel="ibm_quantum_platform", token=key, instance=crn
    )
    return service, crn


def admit_wire(body, receipt):
    value = json.loads(body)
    pubs = value.get("params", {}).get("pubs", [])
    if value.get("program_id") != "sampler" or value.get("dry_run", False) is not False:
        raise ValueError("unexpected sampler request")
    if (
        value.get("cost") != receipt["max_execution_seconds"]
        or len(pubs) != 1
        or len(pubs[0]) != 3
        or pubs[0][2] != receipt["shots"]
    ):
        raise ValueError("SDK request exceeds admitted PUB/shot/time contract")


@contextmanager
def one_submission(service, backend, receipt, path):
    import requests

    for client in [
        getattr(service, "_api_client", None),
        getattr(service, "_active_api_client", None),
        getattr(backend, "_api_client", None),
    ]:
        session = getattr(client, "_session", None)
        if session is not None:
            for adapter in session.adapters.values():
                adapter.max_retries = adapter.max_retries.new(
                    total=0, connect=0, read=0, status=0, redirect=0
                )
    original = requests.sessions.Session.send

    def send(session, request, **kwargs):
        url = urlparse(request.url)
        is_job = (
            request.method == "POST"
            and url.hostname == "quantum.cloud.ibm.com"
            and url.path.rstrip("/") == "/api/v1/jobs"
        )
        if (
            request.method == "POST"
            and url.hostname
            and url.hostname.endswith("ibm.com")
            and "/jobs" in url.path
            and not is_job
        ):
            raise ValueError("unexpected job endpoint; no submission")
        if is_job:
            if receipt["submission_posts"] != 0:
                raise ValueError("second job POST refused")
            receipt["submission_posts"] = 1
            receipt["state"] = "post-started-outcome-uncertain"
            body = (
                request.body.encode() if isinstance(request.body, str) else request.body
            )
            admit_wire(body, receipt)
            receipt["wire_body_sha256"] = qa.digest(body)
            qa.write(path, receipt)
        return original(session, request, **kwargs)

    requests.sessions.Session.send = send
    try:
        yield
    finally:
        requests.sessions.Session.send = original


def submit(args):
    from qiskit import transpile, qpy
    from qiskit_ibm_runtime import SamplerV2

    bundle = Path(args.bundle)
    m, p, circuit = load_bundle(bundle)
    receipt_path = Path(args.receipt)
    if receipt_path.exists():
        raise ValueError(
            "receipt already exists; collect/inspect prior job instead of resubmitting"
        )
    service, crn = connect(args)
    if service.active_instance() != crn:
        raise ValueError("active SDK instance differs from explicitly selected account")
    account = admit_account(
        service.instances(), crn, service.usage(), m["max_execution_seconds"]
    )
    backend = (
        service.backend(args.backend)
        if args.backend
        else service.least_busy(
            operational=True, simulator=False, min_num_qubits=m["qubits"]
        )
    )
    if not backend.status().operational or backend.configuration().simulator:
        raise ValueError("operational hardware backend required")
    physical = transpile(
        circuit, backend=backend, optimization_level=1, seed_transpiler=2510
    )
    # Recheck allowance immediately before creating the one-shot receipt.
    if service.active_instance() != crn:
        raise ValueError("active SDK instance differs from explicitly selected account")
    account = admit_account(
        service.instances(), crn, service.usage(), m["max_execution_seconds"]
    )
    receipt = {
        "schema": "fission.quantum-assist.receipt.v1",
        "bundle_sha256": sha(bundle / "manifest.json"),
        "problem_sha256": m["problem_sha256"],
        "crn_sha256": qa.digest(crn.encode()),
        "backend": backend.name,
        "state": "prepared",
        "submission_posts": 0,
        "shots": m["shots"],
        "max_execution_seconds": m["max_execution_seconds"],
        "dry_run": False,
        "account": account,
        "transpiled_depth": physical.depth(),
        "transpiled_operations": dict(physical.count_ops()),
    }
    with receipt_path.open("x") as f:
        json.dump(receipt, f, indent=2)
    with receipt_path.with_suffix(".qpy").open("xb") as f:
        qpy.dump(physical, f)
    receipt["transpiled_qpy_sha256"] = sha(receipt_path.with_suffix(".qpy"))
    qa.write(receipt_path, receipt)
    sampler = SamplerV2(
        mode=backend,
        options={
            "max_execution_time": m["max_execution_seconds"],
            "dynamical_decoupling": {"enable": False},
            "twirling": {"enable_gates": False, "enable_measure": False},
        },
    )
    with one_submission(service, backend, receipt, receipt_path):
        job = sampler.run([physical], shots=m["shots"], dry_run=False)
    if receipt["submission_posts"] != 1:
        raise ValueError("SDK submission was not observed; inspect workload list")
    receipt.update(state="submitted", job_id=job.job_id())
    qa.write(receipt_path, receipt)
    print("submitted one free-plan QPU job:", job.job_id())


def collect(args):
    if Path(args.output).exists():
        raise ValueError("observation exists; choose a new output to preserve evidence")
    bundle = Path(args.bundle)
    m, p, _ = load_bundle(bundle)
    r = json.loads(Path(args.receipt).read_text())
    if (
        r["state"] != "submitted"
        or r["bundle_sha256"] != sha(bundle / "manifest.json")
        or r["problem_sha256"] != m["problem_sha256"]
    ):
        raise ValueError("unbound or uncertain receipt; inspect IBM workloads")
    if sha(Path(args.receipt).with_suffix(".qpy")) != r["transpiled_qpy_sha256"]:
        raise ValueError("receipt physical circuit differs")
    service, crn = connect(args)
    if qa.digest(crn.encode()) != r["crn_sha256"]:
        raise ValueError("receipt account differs")
    job = service.job(r["job_id"])
    if job.backend().name != r["backend"]:
        raise ValueError("job backend differs")
    status = str(job.status()).upper()
    if status != "DONE":
        raise ValueError("job is not DONE; collect later without resubmitting")
    result = job.result(timeout=50)
    bits = result[0].data.meas
    if bits.num_bits != m["qubits"] or bits.num_shots != m["shots"]:
        raise ValueError("hardware bit/shot width differs")
    counts = {int(value, 2): count for value, count in bits.get_counts().items()}
    packed = {
        "register": "meas",
        "num_bits": bits.num_bits,
        "num_shots": bits.num_shots,
        "array_shape": list(bits.array.shape),
        "byte_order": "SDK BitArray big-endian bitstrings; rows in shot order",
        "packed_hex": bits.array.tobytes().hex(),
    }
    if sum(counts.values()) != m["shots"]:
        raise ValueError("hardware shot count differs")
    summary = qa.summarize_samples(p, counts, "ibm-qpu")
    summary.update(
        job_id=r["job_id"],
        backend_device=r["backend"],
        problem_sha256=m["problem_sha256"],
        dry_run=False,
        metrics=job.metrics(),
        decbench_evaluated=False,
        packed_shots=packed,
        usage_after={
            k: v
            for k, v in service.usage().items()
            if k
            in [
                "usage_limit_seconds",
                "usage_consumed_seconds",
                "usage_remaining_seconds",
                "usage_limit_reached",
            ]
        },
    )
    # Metrics may contain account-bearing metadata; retain only usage and timestamps.
    summary["metrics"] = {
        k: v for k, v in summary["metrics"].items() if k in ["usage", "timestamps"]
    }
    qa.write(args.output, summary)
    print(
        "hardware result collected; candidate def-use verification:",
        summary["verified"],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--directory", required=True)
    prep.add_argument("--solution", required=True)
    prep.add_argument("--output", required=True)
    for name in ["submit", "collect"]:
        cmd = commands.add_parser(name)
        cmd.add_argument("--bundle", required=True)
        cmd.add_argument("--receipt", required=True)
        cmd.add_argument("--credentials-file")
        cmd.add_argument("--prompt", action="store_true")
        if name == "submit":
            cmd.add_argument("--backend")
        else:
            cmd.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.directory, args.solution, args.output)
    else:
        try:
            submit(args) if args.command == "submit" else collect(args)
        except Exception as error:
            # SDK exceptions can echo account/request data. No live response or
            # credential value is printed; uncertain receipts remain on disk.
            print("IBM operation did not complete:", type(error).__name__)
            raise SystemExit(2) from None


if __name__ == "__main__":
    main()
