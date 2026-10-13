import json
import unittest
from unittest.mock import patch

from app.quota_runtime_adapters import PrivilegedGenerationReader, RuntimeReadError


class GenerationReaderTests(unittest.TestCase):
    def test_fixed_command_and_valid_generation(self):
        generation = '12345678-1234-1234-1234-123456789abc:123:456:7:8'
        with patch('app.quota_runtime_adapters._bounded_process', return_value=json.dumps(
                dict(schema_version=1, generation=generation))) as runner:
            self.assertEqual(PrivilegedGenerationReader()(), generation)
        self.assertEqual(runner.call_args.args[0], ['/usr/bin/sudo', '-n', '--',
                         '/usr/local/sbin/family-quota-generation'])
        self.assertEqual(runner.call_args.kwargs['timeout'], 4)

    def test_unknown_duplicate_invalid_or_extra_fields_fail_closed(self):
        good = '12345678-1234-1234-1234-123456789abc:123:456:7:8'
        variants = ['{}', 'null', '{"status":"UNAVAILABLE"}',
                    '{"schema_version":1,"schema_version":1,"generation":"' + good + '"}',
                    json.dumps(dict(schema_version=True, generation=good)),
                    json.dumps(dict(schema_version=1, generation=good, path='/other'))]
        variants += [json.dumps(dict(schema_version=1, generation=value))
                     for value in (None, 'invalid', good.replace(':123:', ':0:'),
                                   good + ':9', good.replace(':456:', ':-1:'))]
        for raw in variants:
            with self.subTest(raw=raw), patch('app.quota_runtime_adapters._bounded_process',
                    return_value=raw), self.assertRaises(RuntimeReadError):
                PrivilegedGenerationReader()()
