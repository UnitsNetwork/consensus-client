# EL freezer repair

Tools for repairing EL (op-geth) nodes whose freezer holds orphaned blocks, and the Blockscout databases indexed from them.

## The problem

Geth moves blocks from its key-value store into the freezer (the "ancient" store under `chaindata/ancient/chain`) as soon as they are at or below the finalized block, and assumes they can never be reorged. A reorg writes the new canonical hashes to the key-value store only; for frozen heights the freezer copy wins, so the switch silently has no effect there.

Before [#81](https://github.com/UnitsNetwork/consensus-client/pull/81), the consensus client reported the head itself as finalized whenever the head was below the contract's finalized block. If that head was a block received from a peer that never made it to the chain contract, geth froze an orphan. After the node switched to the contract's chain, the freezer kept serving the orphan at that height.

Symptoms:

- Peers syncing from the node fail with `Invalid hash progression ... wantparenthash=... haveparenthash=...`.
- `eth_getBlockByNumber(n + 1).parentHash` differs from `eth_getBlockByNumber(n).hash`, while `eth_getBlockByHash` still returns both branches if they weren't deleted.
- Blockscout shows blocks whose parent hash differs from the stored block below.

Only block data and indexes are affected. The state is correct: the node executed the canonical blocks when it switched.

### Why freezer breaks still occur after #81

The consensus client still forwards the live chain contract's `finalizedBlock` value to op-geth. That value can advance in a liquid Waves microblock. The next Waves key block can reference the previous bare key-block ID, discarding every microblock at that height, including the first. If op-geth freezes the reported L2 block before that rollback, the freezer retains the orphan after the L2 chain switches.

On testnet on 2026-11-23, the first microblock at Waves height 4,345,817 contained an `extendMainChain_v3` call that marked L2 block 16,031,020 (`390eaa…`) as finalized. Op-geth froze it. The next Waves key block referenced the bare key block, discarding the microblock and reverting the contract write. The L2 chain switched to `f24514…` at the same height.

**Required fix.** The consensus client must only advertise an L2 hash as finalized to op-geth once the Waves L1 state that records that contract finality marker is itself finalized. This must hold for every Engine API forkchoice update, including payload building and startup sync. Existing freezer breaks still require offline repair.

## Tools

| Tool | Where | What it does |
|---|---|---|
| `fixancients` | [op-geth](https://github.com/UnitsNetwork/op-geth), `cmd/fixancients` | Offline scan and repair of the freezer of a stopped node |
| `fetch-blocks.py` | here | Fetches canonical blocks (with receipts) or their hashes for given breaks, verified as linked chains |
| `check-rpc.py` | here | Online check of a running node's by-number index |
| `find-orphans.sql` | here | Lists wrong consensus blocks in a Blockscout database |

The Python scripts need only the standard library (Python 3.8+). `fetch-blocks.py` needs an endpoint with the `debug` namespace that still has the canonical blocks by hash, e.g. `https://rpc.unit0.dev` or a healthy node. The endpoint's own by-number index doesn't have to be correct: every range is checked to be an unbroken parent-hash chain ending at the expected hash.

### Building `fixancients`

Build it from the op-geth version the node runs, since the freezer format is version-specific. It's a static binary, so it runs in the op-geth image:

```bash
cd op-geth
go test ./cmd/fixancients
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o fixancients-linux-amd64 ./cmd/fixancients
```

Modes:

| Command | Effect |
|---|---|
| `fixancients -chaindata DIR -scan` | Read-only. Reports `BREAK at N: parent P, but frozen N-1 is O` for every parent-hash mismatch, and `HEADER MISMATCH` for a header that doesn't hash to its frozen hash |
| `fixancients -chaindata DIR [-tmpdir DIR] BLOCKS...` | Dry run of the repair: checks the blocks and prints what would change |
| `... -apply BLOCKS...` | Repair: replaces every supplied block that differs from the frozen one |
| `... -restore-head [-apply] BLOCKS...` | Writes a head block that is missing from both the key-value store and the freezer back into the key-value store |
| `... -reindex-txs [-apply] BLOCKS...` | Writes tx lookup entries for supplied canonical blocks that already are in the freezer |

`BLOCKS` are files or directories of `*.hex` files with `debug_getRawBlock` output. A block with transactions needs `<name>.receipts.json` (`debug_getRawReceipts` output) next to `<name>.hex`. Blocks already frozen as-is are skipped, so it's fine to pass a generous range around each break, or the same bundle to every node.

How the repair works:

1. Checks every block: header hash, transactions, uncles and withdrawals roots, receipts against the receipts root.
2. Checks that each contiguous range of replaced blocks links to the frozen blocks below and above it. A `FAIL:` line means the orphaned range starts lower than the supplied blocks: fetch a deeper range.
3. Dumps all frozen items from the lowest replaced block up to `<tmpdir>/fixancients-*.dump`, truncates the freezer there, and appends the dump back with the replacements substituted.
4. Verifies the item count, a checksum of all untouched items, and that the replacements are readable. Fixes the tx lookup index: writes entries for the canonical transactions, deletes entries of orphaned transactions that pointed at a replaced height.

The dump covers everything from the lowest replaced block to the head, so it needs disk space comparable to that part of the freezer.

## Repairing a node

The examples assume op-geth runs in Docker Compose as service `op-geth`, and the tools are in `./fix` on the host.

1. Find the chaindata path: `geth db metadata` logs it in `Allocated cache and file handles database=...`. With the legacy layout it's `/root/.ethereum/chaindata`, with the current one `/root/.ethereum/geth/chaindata`.

   ```bash
   FIX="sudo docker compose run -T --rm --no-deps -v $PWD/fix:/fix --entrypoint /fix/fixancients-linux-amd64 op-geth -chaindata /root/.ethereum/chaindata"
   ```

   `-T` avoids a TTY, which garbles piped output. `fix/` is written by root, so pipe into `sudo tee`.

2. Stop the node and its consensus client, and back up the data directory:

   ```bash
   sudo docker compose stop op-geth waves-node
   sudo cp -a <op-geth data dir> <backup>
   ```

3. Scan:

   ```bash
   $FIX -scan | sudo tee fix/scan.txt
   ```

4. Fetch canonical blocks for the breaks, on any machine with access to the RPC endpoint:

   ```bash
   ./fetch-blocks.py --out fix/blocks < fix/scan.txt
   ```

5. Dry run, then repair, then scan again:

   ```bash
   $FIX -tmpdir /fix /fix/blocks | sudo tee fix/dryrun.txt
   $FIX -tmpdir /fix -apply /fix/blocks | sudo tee fix/apply.txt
   $FIX -scan | sudo tee fix/scan2.txt   # expect "scan done: 0 break(s)"
   ```

   The dry run should show `ok:` lines for every range and no `FAIL:`. If a range fails, rerun step 4 with a larger `--depth`.

6. Start the node and check a repaired height, e.g. `geth attach --exec 'eth.getBlock(N).hash' /root/.ethereum/geth.ipc` in the op-geth container.

Each node froze its own set of orphans, so scan every node. Once one node is clean, nodes that can't be repaired can resync from it.

### Recovering from interrupted or older repairs

- **A head block missing from both stores.** Builds of `fixancients` before the freezer-goroutine fix could lose the head block if the node stopped with a finalized but not yet frozen head. The database then refuses to open with `gap in the chain between ancients [0 - #N] and db [#N+2 - #N+1]`. Fetch block `N+1` (the head hash is in `geth db metadata`) and run `-restore-head` with it.
- **Repairs made before the tx index fix.** Run `-reindex-txs` with the same blocks.
- **A failed `-apply`.** Restore the backup. The dump is kept in `-tmpdir` for inspection.

## Blockscout

Blockscout indexes blocks by number, so it may have stored orphans from a broken node, or from following a reorg live. Fix the node it reads from first, otherwise Blockscout re-fetches the orphans.

1. Find the tops of orphan runs:

   ```sql
   SELECT b.number, b.parent_hash, p.hash AS stored_parent
   FROM blocks b JOIN blocks p ON p.number = b.number - 1 AND p.consensus
   WHERE b.consensus AND b.parent_hash <> p.hash
   ORDER BY b.number;
   ```

2. Get the canonical hashes below each break. The script takes the first hash on each line, which is the expected parent:

   ```bash
   ./fetch-blocks.py --csv < breaks.txt > canonical.csv
   ```

3. List every wrong block (read-only, uses temp tables). With the database in a Compose service `db`:

   ```bash
   sudo docker cp canonical.csv db:/tmp/canonical.csv
   sudo docker cp find-orphans.sql db:/tmp/find-orphans.sql
   sudo docker exec -i db psql --user blockscout -q -f /tmp/find-orphans.sql
   ```

   A run marked `reaches window start: may be deeper` needs a larger `--depth` in step 2.

4. Make Blockscout re-import them, in the backend's remote console (`bin/blockscout remote`), with the list printed by the script:

   ```elixir
   Explorer.Chain.Block.set_refetch_needed([...])
   ```

   This sets `refetch_needed` and adds the heights to `missing_block_ranges`. On re-import, Blockscout takes consensus from the orphans and removes their data. A bare SQL `UPDATE` skips the missing ranges part.

5. Rerun `find-orphans.sql` after the catch-up indexer has processed the heights. It should report no wrong blocks.

## Checking a running node

```bash
./check-rpc.py --rpc http://<node>:8545 0 | tee breaks.txt
```

The output can be fed to `fetch-blocks.py` like a `fixancients -scan` output. Note that `rpc.unit0.dev` is load balanced, so results may differ between requests.
