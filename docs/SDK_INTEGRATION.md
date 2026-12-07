# Stokastisk integration

Pinned target: stokastisk 0.1.0 **build 7** (SHA256 `2c3b0af1…64f4`), vLLM 0.25.1, Python 3.13, Kaggle 2xT4. Build 7 is CPU-audited; its tested equivalent `7rc1` (differs only in build tag and file manifest) ran Qwen2.5 and Gemma 3 1B IT on 2xT4 on 2026-12-06. The `stokastisk` repository's `RELEASE.md` is authoritative.

The connector uses only public SDK APIs: `ServerProcess` (started explicitly by the notebook), `serving.stream_chat`, and the server's `/metrics`. It never imports vLLM or torch and never modifies the SDK. `tests/connector/test_sdk_integration.py` imports the frozen SDK source read-only (no bytecode written) and drives the real `stream_chat` against a fake OpenAI-style server.

Notes: `stream_chat` yields content chunks, not token counts, so Enigma reports **chunks** and shows output tokens as "not reported". Closing the generator closes the SSE socket, which is how Stop reaches vLLM. Run the notebook at `docs/kaggle/enigma_connector_kaggle.ipynb` yourself (it ends with the GPU acceptance checklist). Only Qwen2.5-0.5B TP=1 is a tested HTTP configuration; TP=2/PP=2 serving and other models need separate labelled tests.


## Local GPU isolation (2026-11-21, owner rule)
The development laptop's NVIDIA GPU is never used. Enforced in three layers: `tests/conftest.py` blocks importing `pynvml`/`torch`/`vllm`/CUDA libraries and executing `nvidia-smi`; `ENIGMA_FORBID_LOCAL_GPU=1` is set for tests, the smoke script and the Playwright servers and makes `NvmlSampler()` and `--mode stokastisk` refuse before any NVML call; the Kaggle notebook refuses to run outside `/kaggle` and requires exactly 2 Tesla T4 (SM75). Real-GPU tests are marked remote-only (`ENIGMA_REMOTE_GPU_HOST=1`, set by the notebook). Covered by `tests/test_gpu_isolation.py`.
