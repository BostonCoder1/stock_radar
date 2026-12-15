# Start here

From this project's root, run `make setup`, `make help`, `make demo`, then `make dev`.
Setup requires Python 3.12, Node 20+, npm, make and internet. Fixture execution needs no credentials or private database.

Read [README](README.md), [recorded OpenAI findings](docs/final_project/openai/README.md), and the [paper](docs/final_project/report/Suman_Gautam_Stock_Radar.pdf). Use `make experiments` for fresh offline results. No paid model calls occur by default.

Verification: the backend suite, offline reproduction, TypeScript and production build passed. Fresh dependency installation was not verified with internet access; an offline installation attempt lacked required cached packages. Browser verification was blocked by unavailable Playwright.

## E1–E4 commands

`make setup` installs backend **and** frontend dependencies. Then run `make e1`, `make e2`, `make e3`, or `make e4` for offline execution.

For optional paid inference, securely configure `OPENAI_API_KEY` and `OPENAI_MODEL`, then use `make e2-openai`, `make e3-openai`, or `make e4-openai`. **E1 is deterministic and has no OpenAI mode.** See [the command table and key setup](README.md#optional-openai-setup).
