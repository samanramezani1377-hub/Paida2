#!/usr/bin/env python3
"""Controlled CPU TEI benchmark for 2/4/6 concurrent embedding requests.

The same deterministic payload is sent for each concurrency level. This measures
client-side scheduling wait, end-to-end TEI request latency, throughput, and
container CPU/RAM. TEI's internal queue is not exposed as a stable public API;
raw /metrics snapshots are retained when available for deeper inspection.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import math
import re
import statistics
import subprocess
import threading
import time
from pathlib import Path

import requests


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def memory_bytes(value: str) -> int:
    match = re.match(r"^([0-9]+(?:[.][0-9]+)?)(B|KiB|MiB|GiB)$", value.strip())
    if not match:
        raise ValueError(f"unrecognized Docker memory value: {value!r}")
    units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
    return int(float(match.group(1)) * units[match.group(2)])


def docker_sample(container: str) -> tuple[float, int, float] | None:
    try:
        result = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}", container],
            check=True, capture_output=True, text=True, timeout=10,
        )
        cpu, memory, mem_pct = result.stdout.strip().split("|")
        used = memory.split("/")[0].strip()
        return float(cpu.rstrip("%")), memory_bytes(used), float(mem_pct.rstrip("%"))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def parse_server_timings(container: str, since: str) -> tuple[list[float], list[float], str]:
    try:
        result = subprocess.run(
            ["docker", "logs", "--since", since, "--tail", "20000", container],
            check=True, capture_output=True, text=True, timeout=20,
        )
        raw = result.stdout + result.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return [], [], f"docker_logs_unavailable: {exc}"
    queue_values: list[float] = []
    inference_values: list[float] = []
    for line in raw.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            item = None
        found_structured_timing = False
        if isinstance(item, dict):
            fields = item.get("fields", item)
            if isinstance(fields, dict):
                for key, target in (("queue_time", queue_values), ("inference_time", inference_values)):
                    value = fields.get(key)
                    if value is not None:
                        match = re.search(r"[0-9]+(?:[.][0-9]+)?", str(value))
                        if match:
                            target.append(float(match.group(0)))
                            found_structured_timing = True
        if found_structured_timing:
            continue
        for key, target in (("queue_time", queue_values), ("inference_time", inference_values)):
            match = re.search(rf"{key}[\\\":= ]+([0-9]+(?:[.][0-9]+)?)", line, re.IGNORECASE)
            if match:
                target.append(float(match.group(1)))
    return queue_values, inference_values, raw[-50000:]


def metrics_snapshot(endpoint: str) -> str:
    try:
        response = requests.get(endpoint.rstrip("/") + "/metrics", timeout=5)
        response.raise_for_status()
        interesting = [
            line for line in response.text.splitlines()
            if line and not line.startswith("#")
            and any(token in line.lower() for token in ("queue", "request_duration", "request_latency", "inference"))
        ]
        return "\n".join(interesting)
    except requests.RequestException:
        return "metrics_endpoint_unavailable"


def run_configuration(endpoint: str, container: str, workers: int, batch_size: int,
                      batches: int, texts: list[str]) -> dict:
    samples: list[dict] = []
    resource_samples: list[tuple[float, int, float]] = []
    stop_sampler = threading.Event()

    def sample_resources() -> None:
        while not stop_sampler.is_set():
            sample = docker_sample(container)
            if sample:
                resource_samples.append(sample)
            stop_sampler.wait(1.0)

    sampler = threading.Thread(target=sample_resources, daemon=True)
    sampler.start()
    local = threading.local()

    def request_batch(batch_index: int, submitted_at: float) -> dict:
        started = time.monotonic()
        session = getattr(local, "session", None)
        if session is None:
            session = requests.Session()
            local.session = session
        payload = {
            "inputs": [f"passage: {texts[(batch_index * batch_size + i) % len(texts)]}" for i in range(batch_size)],
            "truncate": True,
        }
        response = session.post(endpoint.rstrip("/") + "/embed", json=payload, timeout=180)
        response.raise_for_status()
        vectors = response.json()
        if not isinstance(vectors, list) or len(vectors) != batch_size:
            raise RuntimeError(f"TEI returned {len(vectors) if isinstance(vectors, list) else 'non-list'} vectors for {batch_size} inputs")
        elapsed = time.monotonic() - started
        return {
            "batch": batch_index,
            "client_queue_wait_seconds": started - submitted_at,
            "request_latency_seconds": elapsed,
            "documents": len(vectors),
        }

    try:
        # Warm the same model before timing; warmup is excluded from all metrics.
        warm_payload = {"inputs": texts[:batch_size], "truncate": True}
        for _ in range(2):
            response = requests.post(endpoint.rstrip("/") + "/embed", json=warm_payload, timeout=180)
            response.raise_for_status()
        metrics_before = metrics_snapshot(endpoint)
        run_started_utc = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        started = time.monotonic()
        next_batch = 0
        pending: dict[concurrent.futures.Future, int] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            while next_batch < batches or pending:
                while next_batch < batches and len(pending) < workers:
                    submitted_at = time.monotonic()
                    future = pool.submit(request_batch, next_batch, submitted_at)
                    pending[future] = next_batch
                    next_batch += 1
                done, _ = concurrent.futures.wait(
                    pending, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    samples.append(future.result())
                    del pending[future]
        elapsed = time.monotonic() - started
        metrics_after = metrics_snapshot(endpoint)
        server_queue, server_inference, server_log_excerpt = parse_server_timings(container, run_started_utc)
    finally:
        stop_sampler.set()
        sampler.join(timeout=3)

    latencies = [item["request_latency_seconds"] for item in samples]
    queue_waits = [item["client_queue_wait_seconds"] for item in samples]
    documents = sum(item["documents"] for item in samples)
    cpus = [item[0] for item in resource_samples]
    memory = [item[1] for item in resource_samples]
    memory_pct = [item[2] for item in resource_samples]
    return {
        "workers": workers,
        "batch_size": batch_size,
        "batches": batches,
        "documents": documents,
        "wall_seconds": elapsed,
        "documents_per_second": documents / elapsed if elapsed else 0,
        "request_latency_avg_seconds": statistics.mean(latencies) if latencies else 0,
        "request_latency_p50_seconds": percentile(latencies, 0.50),
        "request_latency_p95_seconds": percentile(latencies, 0.95),
        "client_queue_wait_avg_seconds": statistics.mean(queue_waits) if queue_waits else 0,
        "client_queue_wait_p95_seconds": percentile(queue_waits, 0.95),
        "tei_server_queue_wait_samples": len(server_queue),
        "tei_server_queue_wait_avg_seconds": statistics.mean(server_queue) if server_queue else None,
        "tei_server_queue_wait_p95_seconds": percentile(server_queue, 0.95) if server_queue else None,
        "tei_server_inference_samples": len(server_inference),
        "tei_server_inference_avg_seconds": statistics.mean(server_inference) if server_inference else None,
        "tei_server_inference_p95_seconds": percentile(server_inference, 0.95) if server_inference else None,
        "tei_server_log_excerpt": server_log_excerpt,
        "tei_metrics_before": metrics_before,
        "tei_metrics_after": metrics_after,
        "embedding_container_cpu_avg_percent_of_one_core": statistics.mean(cpus) if cpus else None,
        "embedding_container_cpu_peak_percent_of_one_core": max(cpus) if cpus else None,
        "embedding_container_memory_avg_bytes": int(statistics.mean(memory)) if memory else None,
        "embedding_container_memory_peak_bytes": max(memory) if memory else None,
        "embedding_container_memory_peak_percent": max(memory_pct) if memory_pct else None,
        "resource_samples": len(resource_samples),
        "request_samples": samples,
        "tei_metrics_before": metrics_before,
        "tei_metrics_after": metrics_after,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8081")
    parser.add_argument("--container", default="embeddings")
    parser.add_argument("--workers", default="2,4,6")
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--batches", type=int, default=16)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    workers_list = [int(value) for value in args.workers.split(",")]
    if not workers_list or any(value < 1 or value > 16 for value in workers_list):
        parser.error("--workers must contain values between 1 and 16")
    if not 1 <= args.batch_size <= 128 or args.batches < max(workers_list):
        parser.error("batch-size must be 1..128 and batches must be >= max(workers)")

    base = (
        "عنوان صفحه فارسی درباره فناوری، اقتصاد، آموزش و خدمات عمومی. "
        "این متن آزمایشی برای سنجش سرعت تولید بردار معنایی در موتور جستجوی پیدا است. "
        "محتوای سند شامل توضیحات، واژگان متنوع و جمله‌های فارسی با طول مشابه صفحات واقعی است. "
    )
    texts = [(base + f"شناسه سند {i}؛ " + (base * 5))[:1200] for i in range(args.batch_size * args.batches)]
    results = []
    for workers in workers_list:
        print(f"Benchmarking workers={workers}, batches={args.batches}, batch_size={args.batch_size}", flush=True)
        result = run_configuration(args.endpoint, args.container, workers, args.batch_size, args.batches, texts)
        results.append(result)
        print(
            f"workers={workers}: {result['documents_per_second']:.2f} docs/s, "
            f"latency p95={result['request_latency_p95_seconds']:.3f}s, "
            f"client queue p95={result['client_queue_wait_p95_seconds']:.4f}s, "
            f"CPU avg/peak={result['embedding_container_cpu_avg_percent_of_one_core']}/"
            f"{result['embedding_container_cpu_peak_percent_of_one_core']}%",
            flush=True,
        )

    report = {
        "benchmark": "paida2-tei-worker-concurrency-v1",
        "endpoint": args.endpoint,
        "container": args.container,
        "same_payload_per_configuration": True,
        "workers_tested": workers_list,
        "results": results,
        "notes": [
            "Each configuration processes the same number of documents and same batch size.",
            "Request latency includes TEI-side waiting and inference; TEI internal queue time is not exposed as a stable API.",
            "Client queue wait measures executor scheduling delay; requests are submitted with a bounded in-flight window equal to worker count.",
            "TEI server queue/inference timings are parsed from container logs when the installed TEI version emits them; missing samples are reported as unavailable.",
            "Container CPU is Docker CPU percent relative to one core; values above 100 mean multiple cores.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Benchmark report: {args.output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
