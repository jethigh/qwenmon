```
  ____ __      _____  ____  ____ ___  ____  ____
 / __ `/ | /| / / _ \/ __ \/ __ `__ \/ __ \/ __ \
/ /_/ /| |/ |/ /  __/ / / / / / / / / /_/ / / / /
\__, / |__/|__/\___/_/ /_/_/ /_/ /_/\____/_/ /_/
  /_/
```

**qwenmon** — a stdlib-only polling daemon that samples GPU/system stats (utilization, VRAM, temps, fan RPM) and LLM throughput (tokens/sec, latency) from sysfs/`/proc` and a llama-server `--metrics` endpoint, appending activity-gated samples to a JSONL log.

## Usage

```sh
uv sync
uv run python -m qwenmon          # daemon
uv run python -m qwenmon.tui      # live read-only dashboard
```

## Development

```sh
uv run ruff format --check . && uv run ruff check .
uv run pyright
uv run pytest
```

See [docs/architecture.md](docs/architecture.md) and [docs/adr/](docs/adr/) for design details.
