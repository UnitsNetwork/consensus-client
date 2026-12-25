#!/usr/bin/env python3
"""Fetches canonical EL blocks that end at given hashes, for repairing frozen orphans.

Each TOPHASH is the hash of a block known to be canonical, normally the expected parent from a
`fixancients -scan` BREAK line. The script fetches DEPTH blocks ending at it (inclusive) and checks
that they form an unbroken parent-hash chain ending exactly at TOPHASH, so the result is trustworthy
even if the RPC endpoint serves a broken by-number index.

Modes:
  default       Saves blocks for `fixancients`: OUT/<number>-<hash>.hex (debug_getRawBlock), and
                OUT/<number>-<hash>.receipts.json (debug_getRawReceipts) for blocks with transactions.
  --csv         Prints "number,\\x<hash>" lines for Blockscout's find-orphans.sql instead.

Hashes are taken from the arguments, or else read from stdin: the first 32-byte hash on each line,
with a 0x or \\x prefix. That accepts `fixancients -scan` output and the Blockscout break query output.

Only the Python standard library is used.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HASH_RE = re.compile(r"(?:0x|\\x)([0-9a-fA-F]{64})")
BATCH = 100


class Rpc:
    def __init__(self, url):
        self.url = url
        self.headers = {"content-type": "application/json", "user-agent": "curl/8.0"}  # some proxies reject Python-urllib

    def batch(self, calls):
        out = []
        for i in range(0, len(calls), BATCH):
            chunk = calls[i:i + BATCH]
            body = json.dumps([{"jsonrpc": "2.0", "id": j, "method": m, "params": p} for j, (m, p) in enumerate(chunk)]).encode()
            for attempt in range(6):
                try:
                    req = urllib.request.Request(self.url, body, self.headers)
                    rs = sorted(json.load(urllib.request.urlopen(req, timeout=120)), key=lambda r: r["id"])
                    break
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                    if attempt == 5:
                        raise SystemExit(f"RPC request failed: {e}")
                    time.sleep(2 * (attempt + 1))
            for r in rs:
                if r.get("error") or r.get("result") is None:
                    raise SystemExit(f"RPC error: {r}")
            out += [r["result"] for r in rs]
        return out

    def one(self, method, params):
        return self.batch([(method, params)])[0]


def linked(blocks):
    return all(y["parentHash"] == x["hash"] for x, y in zip(blocks, blocks[1:]))


def canonical_chain(rpc, top, depth):
    """DEPTH blocks ending at TOP, oldest first. Walks by hash while the endpoint's by-number index
    disagrees (it may be broken itself, or answer from differently broken backends), then batches the
    rest by number and requires it to link to the walked part."""
    walked, h = [], top
    while len(walked) < depth:
        b = rpc.one("eth_getBlockByHash", [h, False])
        if rpc.one("eth_getBlockByNumber", [b["number"], False])["hash"] == h:
            break
        walked.append(b)
        h = b["parentHash"]

    blocks, rest = [], depth - len(walked)
    if rest > 0:
        n = int(rpc.one("eth_getBlockByHash", [h, False])["number"], 16)
        for _ in range(5):
            blocks = rpc.batch([("eth_getBlockByNumber", [hex(k), False]) for k in range(n - rest + 1, n + 1)])
            if blocks[-1]["hash"] == h and linked(blocks):
                break
            print(f"  batch ending at {n} did not link to {h}, retrying", file=sys.stderr)
        else:
            raise SystemExit(f"could not get a linked batch ending at {h}")
    blocks += walked[::-1]

    if blocks[-1]["hash"] != top or not linked(blocks):
        raise SystemExit(f"chain ending at {top} is not linked")
    return blocks, len(walked)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rpc", default="https://rpc.unit0.dev", help="EL JSON-RPC endpoint with the debug namespace (default: %(default)s)")
    ap.add_argument("--depth", type=int, default=2000, help="blocks per range (default: %(default)s)")
    ap.add_argument("--out", default="blocks", help="output directory for block files (default: %(default)s)")
    ap.add_argument("--csv", action="store_true", help="print number,\\x<hash> CSV for find-orphans.sql instead of saving blocks")
    ap.add_argument("tophash", nargs="*", help="canonical block hashes; read from stdin if omitted")
    args = ap.parse_args()

    tops = args.tophash or [f"0x{m.group(1).lower()}" for line in sys.stdin if (m := HASH_RE.search(line))]
    if not tops:
        raise SystemExit("no hashes given")
    rpc = Rpc(args.rpc)
    if not args.csv:
        os.makedirs(args.out, exist_ok=True)

    for top in dict.fromkeys(tops):  # dedup, keep order
        blocks, walked = canonical_chain(rpc, top, args.depth)
        first, last = int(blocks[0]["number"], 16), int(blocks[-1]["number"], 16)
        if args.csv:
            for b in blocks:
                print(f"{int(b['number'], 16)},\\x{b['hash'][2:]}")
            print(f"{top}: {first}..{last}", file=sys.stderr)
            continue

        raws = rpc.batch([("debug_getRawBlock", [b["hash"]]) for b in blocks])
        with_txs = [b for b in blocks if b["transactions"]]
        receipts = rpc.batch([("debug_getRawReceipts", [b["hash"]]) for b in with_txs])
        for b, raw in zip(blocks, raws):
            with open(os.path.join(args.out, f"{int(b['number'], 16)}-{b['hash']}.hex"), "w") as f:
                f.write(raw)
        for b, rc in zip(with_txs, receipts):
            with open(os.path.join(args.out, f"{int(b['number'], 16)}-{b['hash']}.receipts.json"), "w") as f:
                json.dump(rc, f)
        txs = sum(len(b["transactions"]) for b in with_txs)
        print(f"{top}: {first}..{last}, {walked} walked by hash, {len(with_txs)} blocks with {txs} txs", file=sys.stderr)


if __name__ == "__main__":
    main()
