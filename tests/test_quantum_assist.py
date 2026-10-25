import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import quantum_assist as qa
from quantum_assist_ibm import admit_account, admit_wire, circuit_for, one_submission

PROMPT = """pcode-plus-ssa-v0 x86_64 le ptr8 ram_word1
block0 effect0
insn0
%0:8=livein(r30)
%1:8=IntAdd(%0,#1:8)
%2:8=IntAdd(%0,#2:8)
%3:8=IntAdd(%1,%2) @r0
Return(%3) !return e0->e1
"""


class AssistTests(unittest.TestCase):
    def test_interference_and_definition_identity(self):
        p = qa.extract_problem(PROMPT)
        self.assertEqual([v["id"] for v in p["values"]], [1, 2])
        self.assertEqual(p["interference"], [[1, 2]])
        self.assertFalse(qa.verify(p, 0))
        self.assertTrue(qa.verify(p, 1))
        self.assertFalse(qa.verify(p, 3))
        self.assertFalse(qa.verify(p, -1))
        self.assertFalse(qa.verify(p, 4))

    def test_same_statement_rhs_may_reuse_destination(self):
        prompt = PROMPT.replace("%2:8=IntAdd(%0,#2:8)", "%2:8=Copy(%1)")
        p = qa.extract_problem(prompt)
        # %1 is still needed alongside %2 by the next operation.
        self.assertFalse(qa.verify(p, 0))
        chain = prompt.replace("%3:8=IntAdd(%1,%2)", "%3:8=Copy(%2)")
        p = qa.extract_problem(chain)
        self.assertEqual(p["interference"], [])
        self.assertEqual(p["affinities"], [[1, 2]])
        self.assertTrue(qa.verify(p, 0))

    def test_dead_definition_cannot_overwrite_a_live_slot(self):
        prompt = PROMPT.replace("%2:8=IntAdd(%0,#2:8)", "%2:8=Copy(#9:8)").replace(
            "%3:8=IntAdd(%1,%2)", "%3:8=Copy(%1)"
        )
        p = qa.extract_problem(prompt)
        self.assertIn([1, 2], p["interference"])
        self.assertFalse(qa.verify(p, 0))
        self.assertTrue(qa.verify(p, 1))
        self.assertGreater(qa.energy(p, 0), qa.energy(p, 1))

    def test_partial_register_liveins_and_strict_stream(self):
        p = qa.extract_problem(PROMPT.replace("%0:8=livein(r30)", "%0:7=livein(r30)"))
        self.assertEqual(len(p["values"]), 2)
        for bad in [
            PROMPT.replace("%1,%2", "%1,%999"),
            PROMPT.replace("pcode-plus-ssa-v0", "pcode-plus-ssa-v1"),
            PROMPT.replace("Return(%3)", "If(%3)"),
            PROMPT + "junk\n",
        ]:
            with self.assertRaises(ValueError):
                qa.extract_problem(bad)

    def test_no_truncation_and_width_contract(self):
        prompt = "pcode-plus-ssa-v0 x86_64 le ptr8 ram_word1\nblock0 effect0\n"
        prompt += "\n".join(f"%{i}:8=Copy(#1:8)" for i in range(13)) + "\nReturn(%12)\n"
        with self.assertRaises(ValueError):
            qa.extract_problem(prompt)
        with self.assertRaises(ValueError):
            qa.extract_problem(PROMPT, 4)

    def test_tampered_graph_and_intervals_refuse(self):
        p = qa.extract_problem(PROMPT)
        q = copy.deepcopy(p)
        q["interference"] = []
        with self.assertRaises(ValueError):
            qa.verify(q, 0)
        q = copy.deepcopy(p)
        q["values"][0]["last_use"] = q["values"][0]["definition"]
        with self.assertRaises(ValueError):
            qa.validate_problem(q)
        q = copy.deepcopy(p)
        q["statements"][0]["output"] = 1
        with self.assertRaises(ValueError):
            qa.validate_problem(q)

    def test_qubo_matches_direct_cost_for_every_assignment(self):
        p = qa.extract_problem(PROMPT)
        constant, linear, quadratic = qa.qubo(p)
        for mask in range(1 << len(p["values"])):
            x = [(mask >> i) & 1 for i in range(len(linear))]
            value = (
                constant
                + sum(a * b for a, b in zip(linear, x))
                + sum(v * x[i] * x[j] for (i, j), v in quadratic.items())
            )
            self.assertEqual(value, qa.energy(p, mask))

    def test_statevector_and_samples_are_reproducible(self):
        p = qa.extract_problem(PROMPT)
        a = qa.solve(p, 256)
        b = qa.solve(p, 256)
        self.assertAlmostEqual(sum(a["qaoa"]["probabilities"]), 1)
        self.assertEqual(a["simulator"], b["simulator"])
        self.assertEqual(a["exact"]["best_energy"], 0)
        self.assertTrue(qa.verify(p, a["simulator"]["best_mask"]))
        for counts in [{}, {0: 0}, {0: -1}, {"0": 1}]:
            with self.assertRaises(ValueError):
                qa.summarize_samples(p, counts, "invalid")

    def test_odd_interference_cycle_refuses_two_slots(self):
        prompt = PROMPT.replace(
            "%3:8=IntAdd(%1,%2) @r0",
            "%3:8=IntAdd(%0,#3:8)\n%4:8=IntAdd(%1,%2) @r0\n%5:8=IntAdd(%3,%4) @r0",
        ).replace("Return(%3)", "Return(%5)")
        with self.assertRaises(ValueError):
            qa.solve(qa.extract_problem(prompt))

    def test_plan_and_allowance_fail_closed(self):
        crn = "test"
        self.assertEqual(
            admit_account(
                [{"crn": crn, "plan": "open"}],
                crn,
                {"usage_limit_seconds": 600, "usage_consumed_seconds": 2},
                60,
            )["remaining_seconds"],
            598,
        )
        for instances, usage in [
            (
                [{"crn": crn, "plan": "pay-as-you-go"}],
                {"usage_limit_seconds": 600, "usage_consumed_seconds": 0},
            ),
            ([], {}),
            ([{"crn": crn, "plan": "open"}], {}),
            (
                [{"crn": crn, "plan": "open"}],
                {"usage_limit_seconds": 10, "usage_consumed_seconds": 0},
            ),
            (
                [{"crn": crn, "plan": "open"}],
                {"usage_limit_seconds": float("nan"), "usage_consumed_seconds": 0},
            ),
        ]:
            with self.assertRaises(ValueError):
                admit_account(instances, crn, usage, 60)

    def test_archived_official_sdk_wire_obeys_new_budget_guard(self):
        capture = (
            Path(__file__).resolve().parents[1]
            / "experiments/quantum/ibm-hardware-bell-xx/sdk-request.json"
        )
        wire = json.loads(capture.read_text())
        receipt = {"shots": 1024, "max_execution_seconds": 60}
        admit_wire(json.dumps(wire).encode(), receipt)
        for changed in [
            dict(wire, cost=61),
            dict(wire, dry_run=True),
            dict(wire, program_id="other"),
        ]:
            with self.assertRaises(ValueError):
                admit_wire(json.dumps(changed).encode(), receipt)
        changed = copy.deepcopy(wire)
        changed["params"]["pubs"] *= 2
        with self.assertRaises(ValueError):
            admit_wire(json.dumps(changed).encode(), receipt)

    def test_submit_guard_allows_one_post_without_network(self):
        try:
            import requests
        except ImportError:
            self.skipTest("requests absent")
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch, MagicMock
        from urllib3.util import Retry

        session = requests.Session()
        for adapter in session.adapters.values():
            adapter.max_retries = Retry(total=3)
        service = SimpleNamespace(_api_client=SimpleNamespace(_session=session))
        backend = SimpleNamespace(_api_client=service._api_client)
        receipt = {"submission_posts": 0, "shots": 1024, "max_execution_seconds": 60}
        body = {
            "program_id": "sampler",
            "cost": 60,
            "params": {"pubs": [["circuit", [], 1024]]},
        }
        request = requests.Request(
            "POST", "https://quantum.cloud.ibm.com/api/v1/jobs", json=body
        ).prepare()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "receipt.json"
            with patch.object(
                requests.sessions.Session, "send", MagicMock(return_value=object())
            ) as transport:
                with one_submission(service, backend, receipt, path):
                    session.send(request)
                    with self.assertRaises(ValueError):
                        session.send(request)
                self.assertEqual(transport.call_count, 1)
                self.assertEqual(json.loads(path.read_text())["submission_posts"], 1)
                self.assertEqual(session.adapters["https://"].max_retries.total, 0)
        with self.assertRaises(ValueError):
            qa.summarize_samples(qa.extract_problem(PROMPT), {4: 1}, "bad-width")

    def test_captured_hardware_shots_replay_without_network(self):
        from quantum_assist_reproduce import replay_hardware, FIXTURE
        import tempfile
        import shutil

        observed = replay_hardware(FIXTURE)
        self.assertEqual(observed["valid_shots"], 949)
        self.assertEqual(observed["qpu_charge_seconds"], 2)
        self.assertFalse(observed["hardware_reexecuted"])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "capture"
            shutil.copytree(FIXTURE, target)
            p = target / "hardware/result.json"
            r = json.loads(p.read_text())
            raw = bytearray.fromhex(r["packed_shots"]["packed_hex"])
            raw[0] ^= 1
            r["packed_shots"]["packed_hex"] = raw.hex()
            p.write_text(json.dumps(r))
            with self.assertRaises(ValueError):
                replay_hardware(target)

    def test_sdk_circuit_matches_independent_statevector(self):
        try:
            from qiskit.quantum_info import Statevector
        except ImportError:
            self.skipTest("optional Qiskit environment absent")
        p = qa.extract_problem(PROMPT)
        s = qa.solve(p, 128)
        circuit = circuit_for(p, s)
        actual = Statevector.from_instruction(circuit).probabilities()
        self.assertLess(
            max(abs(a - b) for a, b in zip(actual, s["qaoa"]["probabilities"])), 1e-10
        )
        s["problem_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            circuit_for(p, s)


if __name__ == "__main__":
    unittest.main()
