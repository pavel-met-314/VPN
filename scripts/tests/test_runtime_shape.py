import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "runtime_shape", Path(__file__).resolve().parents[1] / "13v-runtime-shape.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
SECRET = "synthetic-secret-do-not-print"


class ShapeTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(api=dict(tag="api"), inbounds=[
            dict(tag="api", listen="127.0.0.1", port=10085),
            dict(tag=SECRET, protocol="vless", settings=dict(clients=[
                dict(email=SECRET, id=SECRET)]))])
        self.reader = Mock()
        self.reader.generation.return_value = "boot:123:99"
        self.reader.config.side_effect = lambda path: json.dumps(self.config).encode()
        self.commands = []
        self.responses = dict(lsi=json.dumps(dict(tags=[SECRET])),
            inbounduser=json.dumps(dict(users=[dict(email=SECRET,
                account={"@type": probe.VLESS_TYPE, "id": SECRET, "flow": SECRET})])))
        self.now = 0

    def runner(self, binary, command, **kwargs):
        self.commands.append((command, kwargs))
        return self.responses[command]

    def run_probe(self):
        return probe.probe(pid=123, binary=Path("/synthetic/xray"),
            config=Path("/synthetic/config"), reader=self.reader,
            runner=self.runner, monotonic=lambda: self.now)

    def test_full_list_shape_and_no_values(self):
        result = self.run_probe()
        self.assertTrue(result["all_config_clients_match"])
        self.assertTrue(result["recognized_vless_account_type"])
        self.assertFalse(result["verified"])
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual([c[0] for c in self.commands], ["lsi", "inbounduser"])
        self.assertEqual(set(self.commands[1][1]), {"server", "tag", "timeout"})

    def test_unknown_field_names_and_types_not_leaked(self):
        self.responses["inbounduser"] = json.dumps({SECRET: SECRET,
            "users": [dict(email=SECRET, account={"@type": SECRET, "id": SECRET})]})
        result = self.run_probe()
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertTrue(result["users_shape"]["unknown_fields"])
        self.assertFalse(result["recognized_vless_account_type"])

    def test_type_candidates_are_booleans_without_unknown_values(self):
        for value, expected in (("xray.proxy.vless.Account", True), (SECRET, False)):
            self.responses["inbounduser"] = json.dumps(dict(users=[dict(email=SECRET,
                account=dict(id=SECRET, type=value))]))
            result = self.run_probe()
            self.assertEqual(result["account_type_candidates"]["type:protobuf_name"], expected)
            self.assertNotIn(SECRET, json.dumps(result))

    def test_missing_ambiguous_empty_and_duplicate_users(self):
        for value, candidate in (({}, False), ({"users": [], "user": []}, False),
                                 ({"users": []}, True), ({"users": [
                                     dict(email=SECRET, account=dict(id=SECRET))] * 2}, True)):
            with self.subTest(value=value):
                self.responses["inbounduser"] = json.dumps(value)
                result = self.run_probe()
                self.assertEqual(result["candidate_users_list"], candidate)
                self.assertFalse(result["all_config_clients_match"])

    def test_invalid_json_and_duplicate_keys_fail(self):
        for raw in ('{"users": [], "users": []}', 'NaN', '{invalid'):
            self.responses["inbounduser"] = raw
            with self.assertRaises(Exception):
                self.run_probe()

    def test_non_loopback_and_multiple_targets_fail_before_rpc(self):
        self.config["inbounds"][0]["listen"] = "0.0.0.0"
        with self.assertRaises(probe.AuditIssue):
            self.run_probe()
        self.assertEqual(self.commands, [])
        self.config["inbounds"][0]["listen"] = "127.0.0.1"
        self.config["inbounds"].append(self.config["inbounds"][1])
        with self.assertRaises(probe.AuditIssue):
            self.run_probe()

    def test_generation_and_deadline_fail(self):
        self.reader.generation.side_effect = ["boot:123:99", "boot:123:changed"]
        with self.assertRaises(probe.AuditIssue):
            self.run_probe()
        self.reader.generation.side_effect = None
        def slow(*args, **kwargs):
            self.now = 13
            return self.runner(*args, **kwargs)
        with self.assertRaises(probe.AuditIssue):
            probe.probe(pid=123, binary=Path("/xray"), config=Path("/config"),
                reader=self.reader, runner=slow, monotonic=lambda: self.now)

    def test_whitelist_and_no_shell(self):
        with patch.object(probe, "_bounded_process", return_value="{}") as process:
            probe.run_read(Path("/xray"), "inbounduser", server="127.0.0.1:10085", tag=SECRET)
            argv = process.call_args.args[0]
            self.assertEqual(argv[1:3], ["api", "inbounduser"])
            self.assertFalse(any("email" in a for a in argv))
            for command in ("adu", "rmu", "restart", "stats"):
                with self.assertRaises(probe.AuditIssue):
                    probe.run_read(Path("/xray"), command, server="127.0.0.1:10085")
            self.assertEqual(process.call_count, 1)

    def test_real_auxiliary_timeout_overflow_and_failed_exit(self):
        for code, options in (("import time; time.sleep(5)", dict(timeout=0.05)),
                              ("print('x'*5000)", dict(limit=100)),
                              ("raise SystemExit(9)", {})):
            with self.subTest(code=code), self.assertRaises(probe.AuditIssue):
                probe._bounded_process([sys.executable, "-c", code], **options)

    def test_cli_errors_are_sanitized(self):
        with patch.object(probe, "probe", side_effect=RuntimeError(SECRET)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(probe.main(["--pid", "123", "--binary", str(Path(sys.executable)),
                                            "--config", str(Path(sys.executable))]), 1)
            self.assertNotIn(SECRET, output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["reason"], "PROBE_UNAVAILABLE")
