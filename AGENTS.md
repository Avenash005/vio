# Repository verification instructions

## Python environment

- Supported local Python is 3.12.10 (`.python-version`). Always use the project virtual environment at `D:\orch\.venv`.
- From the repository root, invoke Python, pip, and pytest with `D:\orch\.venv\Scripts\python.exe`, for example:
  - `D:\orch\.venv\Scripts\python.exe --version`
  - `D:\orch\.venv\Scripts\python.exe -m pip check`
  - `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -q`
- Do not use the machine's global Python interpreter for VIO commands. The global interpreter may have a different Python version and incompatible or missing test plugins.
- Do not install or upgrade dependencies unless the user authorizes it.
- Backend dependencies are installed reproducibly from `backend\requirements.lock.txt` with `--require-hashes`.
- `backend\requirements.txt` remains the editable dependency input. Regenerate the lock only as part of an approved dependency update and verify HTTPX/HTTPCore MCP pinning compatibility.

## Frontend verification

- Run frontend checks from `frontend\`:
  - `npm test`
  - `npm run build`
- Supported local Node.js is 22.18.0 (`.nvmrc`). Use `npm ci` for clean lockfile installs.

## Complete local verification

- From the repository root, run `.\scripts\verify.ps1`. The script explicitly uses `.venv\Scripts\python.exe`, runs `pip check`, the complete backend and frontend test suites, and the frontend production build.
- CI runs backend tests on Windows and Linux, and frontend tests/build on Linux. It uses the exact Python and Node versions above, hash-checked Python requirements, and `npm ci`.

## Performance benchmark

- From the repository root, run the deterministic synthetic SQLite benchmark with:
  `D:\orch\.venv\Scripts\python.exe backend\scripts\benchmark_storage.py`
- The benchmark creates and automatically removes its own temporary SQLite database under the repository root. It does not use live providers.
