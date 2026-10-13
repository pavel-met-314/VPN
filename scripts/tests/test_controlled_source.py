import importlib.util
import http.server
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

spec=importlib.util.spec_from_file_location('controlled_source',
    Path(__file__).resolve().parents[1]/'13j-controlled-source.py')
module=importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class SourceTests(unittest.TestCase):
    def test_producer_pacing_and_two_request_budget(self):
        budget=module.Budget(size=32768,rate=65536)
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),module.handler(budget))
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        base='http://127.0.0.1:'+str(server.server_address[1])
        try:
            for _ in range(2):
                started=time.monotonic()
                with urllib.request.urlopen(base+'/bounded',timeout=3) as response:
                    first=response.read(8192)
                    self.assertGreaterEqual(time.monotonic()-started,0.10)
                    self.assertEqual(first+response.read(),b'x'*32768)
                self.assertGreaterEqual(time.monotonic()-started,0.45)
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(base+'/bounded',timeout=3)
            self.assertEqual(error.exception.code,429)
            error.exception.close()
            self.assertEqual((budget.requests,budget.sent),(2,65536))
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(base+'/other',timeout=3)
            self.assertEqual(error.exception.code,404)
            error.exception.close()
        finally:
            server.shutdown();server.server_close();thread.join()


if __name__=='__main__':
    unittest.main()
