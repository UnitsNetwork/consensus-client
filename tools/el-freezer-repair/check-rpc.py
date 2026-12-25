#!/usr/bin/env python3
"""Checks an EL node's canonical index online: fetches blocks by number and reports every block whose
parentHash differs from the hash served for the number below it.

A break means the node serves a non-canonical block at some height (see README.md). The output uses
the same BREAK format as `fixancients -scan`, so it can be piped into fetch-blocks.py.

This is slower than `fixancients -scan` (roughly 100k blocks per minute against a remote endpoint,
much faster against a local one) but doesn't require stopping the node.

Only the Python standard library is used.
"""
import argparse
import concurrent.futures as cf
import json
import sys
import time
import urllib.error
import urllib.request

BATCH = 100
CHUNK = 50_000


def fetch(url, start, end):
    body = json.dumps(
        [{"jsonrpc": "2.0", "id": n, "method": "eth_getBlockByNumber", "params": [hex(n), False]} for n in range(start, end)]
    ).encode()
    headers = {"content-type": "application/json", "user-agent": "curl/8.0"}
    for attempt in range(8):
        try:
            rs = json.load(urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=60))
            out = {r["id"]: (r["result"]["hash"], r["result"]["parentHash"]) for r in rs if r.get("result")}
            if len(out) == end - start:
                return out
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            pass
        time.sleep(2 * (attempt + 1))
    raise SystemExit(f"failed to fetch blocks {start}..{end - 1}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rpc", default="http://localhost:8545", help="EL JSON-RPC endpoint (default: %(default)s)")
    ap.add_argument("--threads", type=int, default=8, help="parallel requests (default: %(default)s)")
    ap.add_argument("start", type=int, help="first block number")
    ap.add_argument("end", type=int, nargs="?", help="last block number (default: latest)")
    args = ap.parse_args()

    end = args.end
    if end is None:
        req = urllib.request.Request(
            args.rpc,
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode(),
            {"content-type": "application/json", "user-agent": "curl/8.0"},
        )
        end = int(json.load(urllib.request.urlopen(req, timeout=60))["result"], 16)

    breaks, prev = 0, None
    with cf.ThreadPoolExecutor(args.threads) as ex:
        for chunk_start in range(args.start, end + 1, CHUNK):
            chunk_end = min(chunk_start + CHUNK, end + 1)
            blocks = {}
            for part in ex.map(lambda s: fetch(args.rpc, s, min(s + BATCH, chunk_end)), range(chunk_start, chunk_end, BATCH)):
                blocks.update(part)
            for n in range(chunk_start, chunk_end):
                h, parent = blocks[n]
                if prev is not None and parent != prev:
                    print(f"BREAK at {n}: parent {parent}, but canonical {n - 1} is {prev}", flush=True)
                    breaks += 1
                prev = h
            print(f"checked {chunk_end - 1}/{end}", file=sys.stderr, flush=True)
    print(f"check done: {breaks} break(s)", flush=True)


if __name__ == "__main__":
    main()
