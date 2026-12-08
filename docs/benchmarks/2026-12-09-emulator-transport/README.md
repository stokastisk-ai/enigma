# Emulator transport comparison, 2026-12-09 (TEST_ONLY)

The real connector against the Firebase emulator, a fake model, and an assumed 80 ms added to every request. 20 trials each,
seed 7, 40 chunks 40 ms apart, Python 3.13 on an x86_64 developer machine. **Not a GPU, Kaggle or production measurement.**
Connection set-up cost is not modelled, so connection reuse does not show here.

| Run | Connector | Pickup p50 / p95 ms | First chunk to stored p50 / p95 ms | Gap between stored batches p50 / p95 ms | Submit to done p50 / p95 ms | get / query / commit per job | Queries per active minute |
|---|---|---|---|---|---|---|---|
| baseline | `cafc74b` (0.1.0) | 1322 / 3392 | 210 / 310 | 660 / 1040 | 3810 / 5776 | 5 / 3 / 5 | 40 |
| candidate-default | `509aade` (0.2.0) | 925 / 2788 | 114 / 147 | 656 / 1021 | 3155 / 4953 | 2 / 2 / 5 | 24 |
| candidate-interactive | `509aade` (0.2.0) | 377 / 599 | 101 / 166 | 249 / 284 | 2507 / 3066 | 2 / 2 / 10 | 108 |

The "0.2.0" label belongs to these commits only; the connector version is 0.1.0 again.

The interactive profile misses the 500 ms p95 pickup goal under this delay, and it queries more and commits more.

Separately, from the developer machine to `firestore.googleapis.com` (5 `curl` requests, not Kaggle): a warm new connection
spent about 0.4 to 0.5 s on TCP plus TLS before the request could be sent; two requests on one connection took 0.84 s then 0.25 s.

Run again (from the repository root, with the Firebase CLI):

```
firebase emulators:exec --only auth,firestore --project demo-enigma \
  "python3.13 scripts/latency_harness.py --label candidate-default --out default.json"
```

Add `--profile interactive` for the interactive profile. `--connector <checkout>/connector` measures another revision.
