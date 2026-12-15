# Start here

Install Python 3.12, Node.js 20+, npm, and make. From the directory containing this file and `Makefile`, run:

```sh
make setup       # Create .venv and install backend + frontend dependencies
make demo        # Optional: run the offline multi-agent example
```

Setup needs internet; the default demonstration needs no API key or private database. No virtual environment activation is required.

## Run the web application

Open two terminals in the same project directory. Keep each command running.

**Terminal 1 — backend**

```sh
make backend
```

API documentation: http://127.0.0.1:8000/docs

**Terminal 2 — frontend**

```sh
make frontend
```

Open http://localhost:3000 in your browser. Press Ctrl+C in each terminal to stop that service.

Alternatively, `make dev` starts both processes in one terminal. It does not open separate terminal windows; Ctrl+C stops both processes.

## Review the research

- [Paper](docs/final_project/report/Suman_Gautam_Stock_Radar.pdf): methods, measured results, limitations, and future work.
- [Evidence index](docs/final_project/evidence/README.md): experiments, reproduction commands, and audit fields.
- [Recorded OpenAI findings](docs/final_project/openai/README.md): original JSON files and a worked portfolio example; no paid call needed.
- `make results`: measured summary. `make experiments`: fresh offline results. `make help`: all supported commands.

The optional `make bot-demo` illustrates bounded paper execution and emergency shutdown. Continuous historical portfolio-aware selling remains future work; its demo is separate from the research results.

Optional hosted commands are `make e2-openai`, `make e3-openai`, and `make e4-openai`, after configuring credentials; charges apply. E1 is deterministic. See [README](README.md#optional-openai-setup) for configuration and [verification limits](README.md#tests-and-verification-limits) for checks that remain unverified.
