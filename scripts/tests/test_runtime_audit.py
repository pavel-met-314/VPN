import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("runtime_audit", Path(__file__).resolve().parents[1] / "13s-runtime-audit.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

SECRET = "synthetic-private-token-do-not-output"


class RuntimeAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / "xray"
        self.config_path = self.root / "config.json"
        self.config = {"api": {"tag": "api", "services": ["StatsService", "HandlerService"]},
                       "inbounds": [{"tag": "api", "listen": "127.0.0.1", "port": 10085},
                                    {"settings": {"clients": [{"id": SECRET, "email": SECRET, "expiryTime": 9,
                                                               "enable": True}]}, "privateKey": SECRET}],
                       "password": SECRET}
        self.generations = ["boot:123:99"] * 4
        self.commands = []

    def reader(self):
        outer = self
        class Reader:
            def generation(self, pid, binary):
                value = outer.generations.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value
            def config(self, path):
                return json.dumps(outer.config).encode()
        return Reader()

    def runner(self, binary, arguments):
        self.commands.append(arguments)
        return ("Xray 25.8.31 (" + SECRET + ")\n" if arguments == ("version",) else
                "Available commands:\n  statsquery  " + SECRET + "\n  getinboundusers  description\n"
                "  adu  mutates users\n  restart  " + SECRET + "\n")

    def run_audit(self, **kwargs):
        args = dict(pid=123, binary=self.binary, config=self.config_path,
                    reader=self.reader(), runner=self.runner, clock=lambda: 1000)
        args.update(kwargs)
        return audit.audit(**args)

    def test_sanitized_inventory_is_never_verified(self):
        result = self.run_audit()
        self.assertTrue(result["generation_stable"])
        self.assertTrue(result["inventory_complete"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["active_users_rpc_support"], "unknown")
        self.assertEqual(result["xray_version"], "25.8.31")
        self.assertEqual(result["read_cli_commands"], ["getinboundusers", "statsquery"])
        self.assertEqual(result["client_record_count"], 1)
        self.assertEqual(result["expiry_field_count"], 1)
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual(self.commands, [("version",), ("api", "--help")])

    def test_stat_with_spaces_parentheses_and_pid_mismatch(self):
        raw = "123 (xray (synthetic) worker) S " + " ".join(["0"] * 18 + ["99"])
        self.assertEqual(audit.parse_stat(raw, 123), "99")
        for data in (raw.replace("123", "124", 1), raw.replace("99", "secret"), "malformed", raw[:-3]):
            with self.subTest(data=data), self.assertRaises(audit.AuditIssue):
                audit.parse_stat(data, 123)

    def test_linux_reader_checks_boot_process_and_executable_identity(self):
        proc = self.root / "proc"
        (proc / "sys/kernel/random").mkdir(parents=True)
        (proc / "123").mkdir()
        (proc / "sys/kernel/random/boot_id").write_text("00000000-0000-0000-0000-000000000001")
        (proc / "123/stat").write_text("123 (worker (name)) S " + " ".join(["0"] * 18 + ["99"]))
        self.binary.write_bytes(b"fixture")
        os.link(self.binary, proc / "123/exe")
        reader = audit.LinuxReader(proc)
        self.assertEqual(reader.generation(123, self.binary), "00000000-0000-0000-0000-000000000001:123:99")
        other = self.root / "other"
        other.write_bytes(b"different")
        with self.assertRaises(audit.AuditIssue):
            reader.generation(123, other)
        (proc / "sys/kernel/random/boot_id").write_text(SECRET)
        with self.assertRaises(audit.AuditIssue):
            reader.generation(123, self.binary)

    def test_generation_changes_are_not_hidden_by_final_same_identity(self):
        for generations in (["old", "new", "old", "old"], ["old", "old", "old", "new"],
                            ["old", "boot-changed", "boot-changed", "boot-changed"]):
            with self.subTest(generations=generations):
                self.generations = list(generations)
                result = self.run_audit()
                self.assertFalse(result["generation_stable"])
                self.assertFalse(result["inventory_complete"])

    def test_disappearing_or_unreadable_process(self):
        self.generations = [PermissionError(SECRET)]
        result = self.run_audit()
        self.assertEqual(result["unavailable_reasons"], ["PROCESS_UNAVAILABLE"])
        self.assertEqual(self.commands, [])
        self.generations = ["old", "old", "old", FileNotFoundError(SECRET)]
        self.assertFalse(self.run_audit()["generation_stable"])

    def test_config_malformed_duplicate_and_oversized_are_rejected(self):
        for data in (b"{", b"[]", b'{"inbounds":[],"inbounds":[]}',
                     b" " * (audit.MAX_CONFIG + 1), b'{"inbounds":["secret"]}',
                     b'{"inbounds":[],"api":{"services":[1]}}'):
            with self.subTest(size=len(data)), self.assertRaises(audit.AuditIssue):
                audit.inspect_config(data)
        self.config_path.write_bytes(b"x" * 129)
        with self.assertRaises(audit.AuditIssue):
            audit.read_bounded(self.config_path, 128)

    def test_api_external_ambiguous_missing_or_bad_port(self):
        for listen, port in (("0.0.0.0", 10085), ("::", 10085), ("example.com", 10085),
                             ("127.0.0.1", True), ("127.0.0.1", 0)):
            with self.subTest(listen=listen, port=port):
                config = copy.deepcopy(self.config)
                config["inbounds"][0].update(listen=listen, port=port)
                self.assertFalse(audit.inspect_config(json.dumps(config).encode())["api_loopback"])
        self.config["inbounds"].append(copy.deepcopy(self.config["inbounds"][0]))
        self.assertFalse(self.run_audit()["inventory_complete"])
        self.config.pop("api")
        self.assertFalse(audit.inspect_config(json.dumps(self.config).encode())["api_loopback"])

    def test_ipv6_loopback_is_recognized(self):
        self.config["inbounds"][0]["listen"] = "::1"
        self.assertTrue(self.run_audit()["api_loopback"])

    def test_cli_failures_and_absent_commands_are_not_rpc_proof(self):
        def runner(binary, arguments):
            raise audit.AuditIssue(SECRET)
        result = self.run_audit(runner=runner)
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertFalse(result["inventory_complete"])
        self.generations = ["old"] * 4
        result = self.run_audit(runner=lambda b, a: "Xray 25.8.31\n" if a == ("version",) else "Usage: api\n")
        self.assertEqual(result["read_cli_commands"], [])
        self.assertEqual(result["active_users_rpc_support"], "unknown")
        self.assertFalse(result["verified"])

    def test_runner_whitelist_never_calls_mutations(self):
        with patch.object(audit, "_bounded_process", return_value="fixture") as run:
            for args in (("run",), ("api", "adu"), ("restart",), ("api", "statsquery"), ("version", SECRET)):
                with self.assertRaises(audit.AuditIssue):
                    audit.run_read_command(self.binary, args)
            run.assert_not_called()
            audit.run_read_command(self.binary, ("api", "--help"))
            self.assertEqual(run.call_args.args[0], [str(self.binary), "api", "--help"])

    def test_tabbed_help_only_returns_known_tokens(self):
        self.assertEqual(audit.inspect_help("\tstatsquery\tdescription\n\tadu\t" + SECRET
                                            + "\n\t" + SECRET + "\tdescription\n"), ["statsquery"])

    def test_real_child_timeout_output_cap_and_nonzero_hide_output(self):
        self.assertEqual(audit._bounded_process([sys.executable, "-c", "print('fixture')"]).strip(), "fixture")
        for script, timeout, code in (("import time;time.sleep(5)", 0.1, "COMMAND_TIMEOUT"),
                                      ("print('x'*1000000)", 4, "COMMAND_OUTPUT_TOO_LARGE"),
                                      (f"import sys;print('{SECRET}',file=sys.stderr);sys.exit(3)", 4, "COMMAND_FAILED")):
            with self.subTest(code=code), self.assertRaisesRegex(audit.AuditIssue, code) as error:
                audit._bounded_process([sys.executable, "-c", script], timeout=timeout, limit=8192)
            self.assertNotIn(SECRET, str(error.exception))

    def test_cli_sanitizes_exceptions_and_invalid_arguments(self):
        for args in (["--pid", SECRET], ["--pid", "1", "--binary", SECRET, "--config", SECRET, "--unknown", SECRET]):
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                self.assertEqual(audit.main(args), 1)
            self.assertNotIn(SECRET, output.getvalue() + errors.getvalue())
            self.assertFalse(json.loads(output.getvalue())["verified"])
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(audit, "audit", side_effect=RuntimeError(SECRET)), \
                redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(audit.main(["--pid", "1", "--binary", str(self.binary), "--config", str(self.config_path)]), 1)
        self.assertNotIn(SECRET, output.getvalue() + errors.getvalue())

    def test_invalid_inputs_never_invoke_binary(self):
        for changes in ({"pid": True}, {"pid": 0}, {"binary": Path("relative")}, {"config": Path("relative")}):
            with self.subTest(changes=changes):
                result = self.run_audit(**changes)
                self.assertEqual(result["unavailable_reasons"], ["INVALID_AUDIT_INPUT"])
        self.assertEqual(self.commands, [])


if __name__ == "__main__":
    unittest.main()
