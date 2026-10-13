"""Linux localhost-only Vision stats lab; synthetic identities, no panel/VPS."""

import argparse
import concurrent.futures
import http.server
import importlib.util
import json
import os
import socket
import ssl
import subprocess
import threading
import time
import uuid
from pathlib import Path


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_lab(root, ledger_only=False, controlled=False, enforcement=False):
    if not Path("/proc/sys/kernel/osrelease").exists():
        raise RuntimeError("LINUX_REQUIRED")
    root = root.resolve()
    binary = root / "runtime/xray"
    private = root / "private"
    if not private.is_dir():
        raise RuntimeError("PROTECTED_PRIVATE_DIRECTORY_REQUIRED")
    binary.chmod(0o700)
    version = subprocess.check_output([str(binary), "version"], text=True).splitlines()[0]
    if "Xray 26.6.1" not in version:
        raise RuntimeError("UNEXPECTED_XRAY_VERSION")
    os.umask(0o077)
    cert, key = private / "localhost.crt", private / "localhost.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
                   check=True, capture_output=True, timeout=20)
    results = []
    ledger = None
    if ledger_only or controlled or enforcement:
        spec = importlib.util.spec_from_file_location('quota_ledger',
            Path(__file__).with_name('13f-quota-ledger.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ledger = module.Ledger(private / ('shadow-'+uuid.uuid4().hex+'.db'))
    cases = (("shared_enforcement", "disable", True),) if enforcement else (("controlled_parallel", "disable", False), ("controlled_sequential", "disable", False)) if controlled else (("cold_ledger", "disable", False), ("restarted_ledger", "disable", False)) if ledger_only else (
                                ("splice_enabled", "enable", False),
                                 ("splice_disabled", "disable", False),
                                 ("remove_user_live", "disable", True))
    for name, splice, remove in cases:
        if controlled:
            ledger.close()
            database = private / ('controlled-'+uuid.uuid4().hex+'.db')
            ledger = module.Ledger(database)
        folder = private / (name + "-" + uuid.uuid4().hex[:8])
        folder.mkdir(mode=0o700, exist_ok=False)
        ports = {role: free_port() for role in ("primary", "reserve", "socks-primary", "socks-reserve", "api")}
        identity = str(uuid.uuid4())
        email = 'family-pilot-reserve' if controlled else 'synthetic-quota-lab'
        total_sent = [0]
        lock = threading.Lock()

        class Download(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path != "/bounded":
                    self.send_error(404)
                    return
                size = 8 * 1024 * 1024
                self.send_response(200)
                self.send_header("Content-Length", str(size))
                self.end_headers()
                try:
                    for _ in range(size // 8192):
                        self.wfile.write(b"x" * 8192)
                        self.wfile.flush()
                        with lock:
                            total_sent[0] += 8192
                        time.sleep(8192 / (256 * 1024))
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    pass

            def log_message(self, *_args):
                pass

        https = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Download)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(cert, key)
        https.socket = context.wrap_socket(https.socket, server_side=True)
        source_port = https.server_address[1]
        source_thread = threading.Thread(target=https.serve_forever, daemon=True)
        source_thread.start()
        tls_server = {"certificates": [{"certificateFile": str(cert), "keyFile": str(key)}]}
        server = {
            "log": {"loglevel": "debug"}, "stats": {},
            "api": {"tag": "api", "services": ["StatsService", "HandlerService"]},
            "policy": {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}},
            "inbounds": [{"tag": "api-in", "listen": "127.0.0.1", "port": ports["api"],
                          "protocol": "dokodemo-door", "settings": {"address": "127.0.0.1"}}],
            "outbounds": [{"protocol": "freedom", "settings": {"finalRules": [
                {"action": "allow", "ip": ["127.0.0.1/32"], "port": str(source_port)},
                {"action": "block", "ip": ["0.0.0.0/0", "::/0"]}]}}],
            "routing": {"rules": [{"type": "field", "inboundTag": ["api-in"], "outboundTag": "api"}]},
        }
        configs = {"server": server}
        for role in ("primary", "reserve"):
            server["inbounds"].append({
                "tag": role, "listen": "127.0.0.1", "port": ports[role], "protocol": "vless",
                "settings": {"decryption": "none", "clients": [{"id": identity,
                              "email": email, "flow": "xtls-rprx-vision"}]},
                "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": tls_server},
            })
            configs[role] = {"log": {"loglevel": "warning"},
                "inbounds": [{"listen": "127.0.0.1", "port": ports["socks-" + role],
                              "protocol": "socks", "settings": {"auth": "noauth"}}],
                "outbounds": [{"protocol": "vless", "settings": {"vnext": [{
                    "address": "127.0.0.1", "port": ports[role], "users": [{"id": identity,
                    "encryption": "none", "flow": "xtls-rprx-vision"}]}]},
                    "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {
                        "certificates": [{"certificateFile": str(cert), "usage": "verify"}],
                        "serverName": "localhost", "fingerprint": "chrome"}}}]}
        processes, logs = [], []
        samples, removals = [], []

        def api(command, *arguments):
            return subprocess.run([str(binary), "api", command, "--server=127.0.0.1:" + str(ports["api"]),
                                   *arguments], capture_output=True, text=True, timeout=5)

        def download(role):
            response = subprocess.run(["curl", "--proxy", "socks5h://127.0.0.1:" + str(ports["socks-" + role]),
                "--cacert", str(cert), "--connect-timeout", "5", "--max-time", "45", "--silent", "--fail",
                "--output", "/dev/null", "--write-out", "%{http_code} %{size_download}",
                f"https://127.0.0.1:{source_port}/bounded"], capture_output=True, text=True, timeout=50)
            fields = response.stdout.split()
            return {"role": role, "exit": response.returncode, "http": fields[0] if fields else None,
                    "downloaded": int(float(fields[1])) if len(fields) == 2 else 0,
                    "requested":8388608,"time_ms":int(time.time()*1000)}

        def generation():
            pid = processes[0].pid
            ticks = Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]
            return Path('/proc/sys/kernel/random/boot_id').read_text().strip()+f':{pid}:{ticks}'

        executor = None
        if enforcement:
            spec_executor = importlib.util.spec_from_file_location('quota_executor',
                Path(__file__).with_name('13k-quota-executor.py'))
            executor_module = importlib.util.module_from_spec(spec_executor)
            spec_executor.loader.exec_module(executor_module)
            executor = executor_module.Executor(folder/'intents.db')

            class LocalAdapter:
                def generation(self):
                    return generation()

                def disable(self, role):
                    inbound = next(i for i in server['inbounds'] if i['tag'] == role)
                    inbound['settings']['clients'] = []
                    # Persist configuration before changing live validator state.
                    (folder/'server.json').write_text(json.dumps(server))
                    removed = api('rmu', '-tag='+role, email)
                    if removed.returncode:
                        raise RuntimeError('LOCAL_REMOVE_FAILED')

                def blocked(self, role):
                    persisted = json.loads((folder/'server.json').read_text())
                    empty = not next(i for i in persisted['inbounds'] if i['tag']==role)['settings']['clients']
                    probe = download(role)
                    return empty and probe['exit'] != 0 and probe['downloaded'] == 0

                def restart(self):
                    processes[0].terminate(); processes[0].wait(timeout=5)
                    processes[0] = subprocess.Popen(
                        [str(binary), 'run', '-config', str(folder/'server.json')],
                        stdout=logs[0], stderr=logs[0], env=dict(os.environ, XRAY_BUF_SPLICE='disable'))
                    time.sleep(1)
                    if processes[0].poll() is not None:
                        raise RuntimeError('LOCAL_RESTART_FAILED')

            local_adapter = LocalAdapter()

        try:
            for role, config in configs.items():
                path = folder / (role + ".json")
                path.write_text(json.dumps(config))
                validation = subprocess.run([str(binary), "run", "-test", "-config", str(path)],
                                            capture_output=True, timeout=10)
                if validation.returncode:
                    raise RuntimeError("LAB_CONFIG_REJECTED")
                log = (folder / (role + ".log")).open("w")
                logs.append(log)
                env = dict(os.environ)
                env.pop("xray.buf.splice", None)
                if role == "server":
                    env["XRAY_BUF_SPLICE"] = splice
                processes.append(subprocess.Popen([str(binary), "run", "-config", str(path)],
                                                  stdout=log, stderr=log, env=env))
            time.sleep(2)
            if any(p.poll() is not None for p in processes):
                raise RuntimeError("LAB_PROCESS_FAILED")
            start = time.monotonic()
            if controlled:
                core_generation = {'pid':processes[0].pid,
                                   'start_ticks':generation().rsplit(':',1)[1],
                                   'splice_flags':['XRAY_BUF_SPLICE=disable']}
                baseline_raw = api('statsquery','-pattern=user>>>','-reset=false')
                if baseline_raw.returncode or json.loads(baseline_raw.stdout).get('stat',[]):
                    raise RuntimeError('COLD_BASELINE_REQUIRED')
                baseline = {'generation_stable':True,'core_generation':core_generation,
                            'raw_stats':{},'raw_observed_ms':int(time.time()*1000)}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                sequential = controlled and name == 'controlled_sequential'
                futures = [pool.submit(download, role) for role in (("primary",) if sequential else ("primary", "reserve"))]
                while time.monotonic() - start < (95 if sequential else 60):
                    before_generation = generation() if ledger else None
                    response = api("statsquery", "-pattern=user>>>", "-reset=false")
                    if response.returncode:
                        raise RuntimeError("LAB_STATS_QUERY_FAILED")
                    stats = json.loads(response.stdout).get("stat", [])
                    samples.append({"seconds": round(time.monotonic() - start, 3),
                                    "core_bytes": sum(int(s.get("value", 0)) for s in stats),
                                    "source_bytes": total_sent[0]})
                    if ledger:
                        counters = {s['name'].rsplit('>>>',1)[1]:int(s.get('value',0))
                                    for s in stats if s['name'].startswith('user>>>'+email+'>>>')}
                        stable = before_generation==generation()
                        if controlled:
                            samples[-1].update(raw_stats=counters,core_generation=core_generation,
                                generation_stable=stable,raw_observed_ms=int(time.time()*1000))
                        samples[-1]['ledger'] = ledger.observe(str(time.time_ns())+':'+name+':'+str(len(samples)),
                            node='local-lab',email=email,generation=before_generation,
                            counters=counters,stable=stable)
                    if sequential and len(futures)==1 and futures[0].done():
                        futures.append(pool.submit(download,'reserve'))
                    if enforcement and not removals and ledger.used(email) >= 2 * 1024 * 1024:
                        result_status = executor.apply(email, 'synthetic-period', terminate=True,
                                                       adapter=local_adapter)
                        removals.append({'status':result_status,'used_at_trigger':ledger.used(email),
                                         'old_generation':before_generation,
                                         'new_generation':generation()})
                        break
                    if remove and not enforcement and not removals and total_sent[0] >= 2 * 1024 * 1024:
                        for role in ("primary", "reserve"):
                            removed = api("rmu", "-tag=" + role, "synthetic-quota-lab")
                            removals.append({"role": role, "success": "Removed 1 user(s)" in removed.stdout,
                                             "seconds": round(time.monotonic() - start, 3)})
                    if all(f.done() for f in futures) and samples[-1]["seconds"] > 3:
                        break
                    time.sleep(1)
                requests = [f.result(timeout=5) for f in futures]
            result = {"case": name, "version": version, "requests": requests, "samples": samples,
                      "removals": removals, "source_bytes": total_sent[0]}
            if controlled:
                time.sleep(2)
                final = json.loads(api('statsquery','-pattern=user>>>','-reset=false').stdout).get('stat',[])
                counters = {s['name'].rsplit('>>>',1)[1]:int(s.get('value',0)) for s in final}
                after = {'raw_stats':counters,'core_generation':core_generation,
                         'generation_stable':generation()==before_generation,
                         'raw_observed_ms':int(time.time()*1000)}
                ledger.observe(str(time.time_ns())+':settled',node='local-lab',email=email,
                               generation=before_generation,counters=counters,stable=after['generation_stable'])
                spec_compare = importlib.util.spec_from_file_location('shadow_compare',
                    Path(__file__).with_name('13h-shadow-compare.py'))
                comparator = importlib.util.module_from_spec(spec_compare)
                spec_compare.loader.exec_module(comparator)
                result['comparison'] = comparator.compare(dict(before=baseline,after=after,
                                                requests=requests,samples=samples),database)
            # Probe a fresh connection after removing both validator entries.
            if remove:
                result["new_connections"] = [download(role) for role in ("primary", "reserve")]
            if enforcement:
                assert removals and removals[0]['status']=='CONFIRMED'
                assert removals[0]['old_generation'] != removals[0]['new_generation']
                assert all(0 < r['downloaded'] < r['requested'] and r['exit'] != 0 for r in requests)
                assert all(r['downloaded']==0 and r['exit']!=0 for r in result['new_connections'])
                result['enforcement']='PASS'
                executor.apply(email, 'synthetic-period', terminate=True, adapter=local_adapter)
                assert generation()==removals[0]['new_generation']
        finally:
            if executor:
                executor.close()
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
            for log in logs:
                log.close()
            https.shutdown()
            https.server_close()
            source_thread.join(timeout=3)
        result["splice_logged"] = "CopyRawConn splice" in (folder / "server.log").read_text(errors="replace")
        results.append(result)
        (root / ("enforcement-lab-results.json" if enforcement else "controlled-lab-results.json" if controlled else "ledger-lab-results.json" if ledger else "local-lab-results.json")).write_text(json.dumps(results, indent=2))
        print(json.dumps({key: value for key, value in result.items() if key != "samples"}), flush=True)
    if ledger:
        ledger.close()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument('--ledger-only',action='store_true')
    parser.add_argument('--controlled',action='store_true')
    parser.add_argument('--enforcement',action='store_true')
    arguments = parser.parse_args()
    try:
        if sum((arguments.ledger_only, arguments.controlled, arguments.enforcement)) > 1:
            raise ValueError('ONE_LAB_MODE_REQUIRED')
        run_lab(arguments.directory,arguments.ledger_only,arguments.controlled,arguments.enforcement)
    except Exception as error:
        print("LOCAL_QUOTA_LAB_ERROR: " + type(error).__name__, flush=True)
        raise SystemExit(1)
