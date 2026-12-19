# Alcovia Assistant Tool Service

The tool layer for the Alcovia assistant: `GET /tools`, `POST /tools/<tool_name>`, `POST /reset`. Python 3.13 + FastAPI.

## Run

```bash
python -m venv .venv && .venv\Scripts\activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn app.main:app --port 8000           # single command to start the service
pytest -q                                            # 109 tests
```

Optional overrides: `ALCOVIA_DATA_DIR` and `ALCOVIA_ACTIONS_LOG`. An optional local playground UI (`app/ui.html`) is also served at `GET /` for manual exploration; it is separate from the tool API contract.

## Layout & Data-Systems Design

- **Single source of truth (`app/store.py`):** Timezone comes from `meta.json` and scheduling rules (notice window, monthly reschedule limit, blackout dates) are derived on load from the latest deduplicated `faqs.json`—nothing is hardcoded, and `GET /tools` descriptions are generated from the same derived policy so docs and code cannot drift.
- **WAL durability, atomicity & replay (`app/store.py`):** `actions_log.jsonl` acts as a write-ahead log. Each mutation is assigned a monotonic `seq` and deterministic `idempotency_key`, then flushed + `fsync`ed *before* updating in-memory state (zero partial state on disk failure). On restart, valid WAL entries are replayed with `idempotency_key` deduplication (ignoring a torn trailing line); `POST /reset` atomically swaps a fresh snapshot and truncates the log.
- **Serializability & indexes (`app/main.py`, `app/store.py`):** Requests execute under `store.lock` in a worker threadpool (`run_in_threadpool`) so blocking I/O never stalls the event loop, preventing write skew on concurrent mentor slots or shared monthly quotas and eliminating mid-reset torn reads. Secondary indexes (`sessions_by_student`, `sessions_by_mentor`) back O(1) lookups.
- **One place for rules (`app/auth.py`, `app/tools.py`, `app/faq_search.py`):** `auth.py` is the sole authorization boundary; `validate_args` enforces the published JSON Schemas centrally; `faq_search.py` does audience-filtered lexical search.

## What I Found in the Data

- **Time:** `S007`/`S008` are UTC (`Z`), the rest `+05:30`. `S007` is 11:30 IST (1.5h after `now`). `S006` is past but still `scheduled`; `S009` is future but `cancelled`; `S068` (`ST015`) is booked on 3 Jan inside the winter break.
- **Duplicates, nulls & messy fields:** `S057` is duplicated; `S011` has null notes; `ST011` is `" aarav khanna"` (same first name & coach as `ST003`); `L010` has `"st003"`; `L006`, `L023`, `L042` use `DD/MM/YYYY`.
- **Shape & contradictions:** `P004` has two children, `ST008` has two parents, `ST013` is `paused`, `ST015` has no roadmap or logs. `ST002`'s roadmap (1 Dec) marks `"Build the first prototype"` `done`, while `L057` (18 Dec) says it is still pending.
- **Sensitive content & superseded policies:** `S012`'s `internal_note` is confidential ("flag to coach"); `S010`'s contains a prompt injection. `F020`/`F021` are `internal`. `F017` supersedes `F002`; `F018` supersedes `F003`. Historical mentor overlaps (`S010`/`S013`, `S012`/`S027`, `S039`/`S057`) are left untouched; new bookings are checked.

## Decisions & Tradeoffs

1. **Privacy first:** Access is checked before lookup; unauthorized and nonexistent `student_id`s both return `forbidden` (anti-enumeration). Phones, emails, and `parent_ids` are never exposed. `internal_note` and internal FAQs are coach-only; mentor-overlap errors never name the other student.
2. **Say so rather than guess:** Missing roadmaps return `not_found`; out-of-scope FAQ queries return `[]`; untrustworthy records (`ST002`, `S006`, `S068`) carry a `warnings` array without altering stored values.
3. **Actions & error codes:** Rescheduling enforces the derived notice window, monthly per-student quota (shared across parents), blackout dates (start and end time), future/scheduled/active-student checks, and student/mentor overlap checks. `needs_clarification` covers omitted/ambiguous `student_id`s and date-only timestamps; `invalid_request` covers malformed input and policy refusals.
4. **Tradeoffs:** Monthly reschedule counts only track actions in `actions_log.jsonl` (historical reschedules aren't in the dataset). FAQ matching is deterministic lexical + synonym search rather than embedding-based semantic search.
