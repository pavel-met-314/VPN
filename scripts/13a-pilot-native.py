"""Bounded native Xray probes using only the synthetic pilot credentials."""

import argparse
import concurrent.futures
import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path


def state(folder=None):
    with sqlite3.connect("file:/etc/x-ui/x-ui.db?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        canonical = connection.execute(
            "SELECT total_gb,expiry_time,enable,limit_ip FROM clients WHERE email=?",
            ("family-pilot-reserve",),
        ).fetchone()
        traffic = connection.execute(
            "SELECT up,down,total,expiry_time,enable FROM client_traffics WHERE email=?",
            ("family-pilot-reserve",),
        ).fetchall()
    result = {"canonical": canonical, "traffic": traffic, "time_ms": int(time.time() * 1000)}
    if folder is not None:
        try:
            generation = json.loads((folder / "generation.json").read_text())
            result["core_generation"] = generation["core"]
            binary = next(p for p in Path("/usr/local/x-ui/bin").glob("xray-linux*") if p.is_file())
            response = subprocess.run([str(binary), "api", "statsquery",
                "--server=127.0.0.1:" + str(generation["api_port"]),
                "-pattern=user>>>family-pilot-reserve>>>", "-reset=false"],
                capture_output=True, text=True, timeout=4)
            if response.returncode:
                raise RuntimeError("RAW_STATS_UNAVAILABLE")
            stats = json.loads(response.stdout).get("stat", [])
            result["raw_stats"] = {s["name"].rsplit(">>>", 1)[1]: int(s.get("value", 0)) for s in stats}
            result["raw_observed_ms"] = int(time.time() * 1000)
            current = generation["core"]
            observed_start = Path(f'/proc/{current["pid"]}/stat').read_text().split()[21]
            result["generation_stable"] = observed_start == current["start_ticks"]
        except Exception as error:
            result["raw_error"] = type(error).__name__
            result["generation_stable"] = False
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--with-raw", action="store_true")
    parser.add_argument("--paced", action="store_true", help="Bound test downloads to 512 KiB/s")
    parser.add_argument("--source-ready", type=Path, help="Prepared bounded loopback HTTPS source")
    parser.add_argument('--settle-seconds', type=int, default=15)
    parser.add_argument("phase", choices=("handshake", "sequential", "parallel", "preload", "exhaust", "expiry", "disable", "blocked"))
    args = parser.parse_args()
    if not 15 <= args.settle_seconds <= 45:
        raise ValueError('BOUNDED_SETTLE_REQUIRED')
    monitored = args.phase in ("exhaust", "expiry", "disable")
    folder = args.directory.resolve()
    if folder != Path(__file__).resolve().parent:
        raise RuntimeError("UNEXPECTED_TEST_DIRECTORY")
    source = None
    if args.source_ready:
        if args.phase not in ('sequential', 'parallel') or args.paced:
            raise RuntimeError('CONTROLLED_SOURCE_REQUIRES_UNPACED_TRANSFER')
        path = args.source_ready.resolve()
        if path.name != 'source-ready.json' or folder not in path.parents:
            raise RuntimeError('SOURCE_OUTSIDE_PILOT_DIRECTORY')
        source = json.loads(path.read_text())
        if (source.get('listen') != '127.0.0.1' or type(source.get('port')) is not int
                or not 1024 <= source['port'] <= 65535
                or source.get('size_per_request') != 8388608 or source.get('max_requests') != 2
                or source.get('rate_per_request') != 262144 or source.get('duration') != 180):
            raise RuntimeError('UNEXPECTED_CONTROLLED_SOURCE')
        if not (path.parent/'localhost.crt').is_file():
            raise RuntimeError('SOURCE_CA_REQUIRED')
    def sample():
        return state(folder if args.with_raw else None)
    binary = next(p for p in Path("/usr/local/x-ui/bin").glob("xray-linux*") if p.is_file())
    roles = {"primary": 10881, "reserve": 10882}
    for port in roles.values():
        with socket.socket() as check:
            if check.connect_ex(("127.0.0.1", port)) == 0:
                raise RuntimeError("TEST_SOCKS_PORT_OCCUPIED")
    processes = []
    logfiles = []
    os.umask(0o077)
    result = {"phase": args.phase, "paced": args.paced, "before": sample(), "requests": []}
    monitoring_done = threading.Event()
    samples = []

    def monitor():
        while not monitoring_done.wait(1):
            samples.append(sample())

    def request(role, size):
        started_ms = int(time.time() * 1000)
        url = (f"https://speed.cloudflare.com/__down?bytes={size}" if size
               else "https://www.cloudflare.com/cdn-cgi/trace")
        if source:
            url = 'https://127.0.0.1:'+str(source['port'])+'/bounded'
        options = [
            "curl", "--proxy", f"socks5h://127.0.0.1:{roles[role]}",
            "--connect-timeout", "10", "--max-time", "90" if monitored else "45", "--fail", "--silent",
            "--write-out", "%{http_code} %{size_download} %{num_connects}\n",
        ]
        if args.paced and not monitored:
            options.extend(["--limit-rate", "512K"])
        if source:
            options.extend(['--cacert',str(args.source_ready.resolve().parent/'localhost.crt')])
        if monitored or args.phase == "preload":
            # The public probe endpoint rejects larger downloads. Reuse one
            # HTTPS connection for bounded 8 MiB transfers per role.
            options.append("--fail-early")
            if monitored:
                options.extend(["--limit-rate", "512K"])
            transfers_count = 4 if args.phase == "exhaust" else 2 if args.phase == "preload" else 3
            for _ in range(transfers_count):
                options.extend(["--output", "/dev/null", "--url",
                                "https://speed.cloudflare.com/__down?bytes=8388608"])
        else:
            options.extend(["--output", "/dev/null", "--url", url])
        response = subprocess.run(options, capture_output=True, text=True,
                                  timeout=95 if monitored else 50)
        transfers = [line.split() for line in response.stdout.splitlines() if len(line.split()) == 3]
        return {"role": role, "exit": response.returncode,
                'started_ms': started_ms,
                "http": transfers[-1][0] if transfers else None,
                "transfers": [{"http": fields[0], "bytes": int(float(fields[1])),
                               "new_connections": int(fields[2])} for fields in transfers],
                "downloaded": sum(int(float(fields[1])) for fields in transfers),
                "requested": size, "time_ms": int(time.time() * 1000)}

    try:
        for role in roles:
            config = folder / ("client-" + role + ".json")
            config.chmod(0o600)
            log = (folder / ("client-" + role + "-" + args.phase + ".log")).open("w")
            logfiles.append(log)
            processes.append(subprocess.Popen([str(binary), "run", "-config", str(config)],
                                              stdout=log, stderr=log))
        time.sleep(2)
        if any(process.poll() is not None for process in processes):
            raise RuntimeError("TEST_CLIENT_START_FAILED")
        size = {"handshake": 0, "blocked": 0, "sequential": 8 * 1024 * 1024,
                "parallel": 8 * 1024 * 1024, "preload": 16 * 1024 * 1024,
                "exhaust": 32 * 1024 * 1024,
                "expiry": 24 * 1024 * 1024, "disable": 24 * 1024 * 1024}[args.phase]
        monitor_thread = None
        if monitored or args.with_raw:
            monitor_thread = threading.Thread(target=monitor, daemon=True)
            monitor_thread.start()
        if args.phase == "disable":
            (folder / "disable-ready.json").write_text(json.dumps(sample()))
        if args.phase in ("parallel", "preload") or monitored:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                result["requests"] = list(pool.map(lambda role: request(role, size), roles))
        else:
            for role in roles:
                result["requests"].append(request(role, size))
                if args.phase == "sequential":
                    time.sleep(12)
                    result.setdefault("intermediate", []).append(sample())
        time.sleep(args.settle_seconds)
        monitoring_done.set()
        if monitor_thread is not None:
            monitor_thread.join(timeout=2)
        result["after"] = sample()
        if samples:
            result["samples"] = samples
        target = folder / ("native-" + args.phase + "-result.json")
        target.write_text(json.dumps(result))
        summary = {key: value for key, value in result.items() if key != "samples"}
        if samples:
            exceeded = [sample for sample in samples if sample["traffic"][0][0] + sample["traffic"][0][1] >= 67108864]
            disabled = [sample for sample in samples if not sample["traffic"][0][4]]
            summary["first_exceeded_ms"] = exceeded[0]["time_ms"] if exceeded else None
            summary["first_disabled_ms"] = disabled[0]["time_ms"] if disabled else None
            expired = [sample for sample in samples if sample["canonical"][1] > 0
                       and sample["time_ms"] >= sample["canonical"][1]]
            summary["first_expired_ms"] = expired[0]["time_ms"] if expired else None
        print(json.dumps(summary), flush=True)
    finally:
        monitoring_done.set()
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        for log in logfiles:
            log.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("NATIVE PILOT ERROR: " + type(error).__name__, flush=True)
        raise SystemExit(1)
