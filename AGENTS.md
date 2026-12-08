# Repository verification instructions

## Python environment

- Always use the project virtual environment at `D:\orch\.venv`.
- From the repository root, invoke Python, pip, and pytest with `D:\orch\.venv\Scripts\python.exe`, for example:
  - `D:\orch\.venv\Scripts\python.exe --version`
  - `D:\orch\.venv\Scripts\python.exe -m pip check`
  - `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -q`
- Do not use the machine's global Python interpreter for VIO commands. The global interpreter may have a different Python version and incompatible or missing test plugins.
- Do not install or upgrade dependencies unless the user authorizes it.

## Frontend verification

- Run frontend checks from `frontend\`:
  - `npm test`
  - `npm run build`

## Performance benchmark

- From the repository root, run the deterministic synthetic SQLite benchmark with:
  `D:\orch\.venv\Scripts\python.exe backend\scripts\benchmark_storage.py`
- The benchmark creates and automatically removes its own temporary SQLite database under the repository root. It does not use live providers.
