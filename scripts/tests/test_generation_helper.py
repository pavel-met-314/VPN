import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / 'family-quota-generation'
loader = importlib.machinery.SourceFileLoader('generation_helper', str(path))
spec = importlib.util.spec_from_loader(loader.name, loader)
helper = importlib.util.module_from_spec(spec)
loader.exec_module(helper)


class GenerationHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.proc = Path(self.temp.name) / 'proc'
        self.binary = Path(self.temp.name) / 'xray'
        self.binary.write_bytes(b'synthetic')
        boot = self.proc / 'sys/kernel/random/boot_id'
        boot.parent.mkdir(parents=True)
        boot.write_text('12345678-1234-1234-1234-123456789abc')
        self.process(100)
        self.process(200)
        children = self.proc / '100/task/100/children'
        children.parent.mkdir(parents=True)
        children.write_text('200')
        os.link(self.binary, self.proc / '200/exe')

    def process(self, pid):
        directory = self.proc / str(pid)
        directory.mkdir()
        (directory / 'stat').write_text(str(pid) + ' (name with ) bracket) S ' + '0 ' * 18 + '123')

    def test_exact_binary_and_starttime(self):
        value = helper.discover(100, proc=self.proc, binary=self.binary)
        self.assertTrue(value.startswith('12345678-1234-1234-1234-123456789abc:200:123:'))

    def test_wrong_or_ambiguous_binary_is_rejected(self):
        alternate = self.binary.parent / 'other'
        alternate.write_bytes(b'other')
        with self.assertRaises(ValueError):
            helper.discover(100, proc=self.proc, binary=alternate)
        self.process(201)
        os.link(self.binary, self.proc / '201/exe')
        (self.proc / '100/task/100/children').write_text('200 201')
        with self.assertRaises(ValueError):
            helper.discover(100, proc=self.proc, binary=self.binary)

    def test_parent_pid_reuse_is_rejected(self):
        original = helper.starttime
        calls = 0
        def changed(proc, pid):
            nonlocal calls
            if pid == 100:
                calls += 1
                return calls
            return original(proc, pid)
        with patch.object(helper, 'starttime', side_effect=changed), self.assertRaises(ValueError):
            helper.discover(100, proc=self.proc, binary=self.binary)

    def test_external_arguments_are_rejected_before_command(self):
        with patch.object(helper.os, 'geteuid', return_value=0, create=True), \
                patch.object(helper.sys, 'argv', ['helper', '/other']), \
                patch.object(helper.subprocess, 'run') as runner, self.assertRaises(ValueError):
            helper.main()
        runner.assert_not_called()
