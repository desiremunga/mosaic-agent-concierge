"""Local model access, with the memory discipline this machine needs.

The Concierge's core behaviour - intent routing, agent discovery,
orchestration, permission gating, approval - is DETERMINISTIC. A model
only ever adds a researched narrative on top of a result that already
stands on its own. If the model is slow, absent or unhelpful, the
deterministic result is what the user gets, labelled as such.

ONE MODEL AT A TIME
-------------------
This machine has roughly 15.8 GB of RAM and about 5 GB free. One local
model fits. Loading a SECOND while one is resident does not fail with an
error - it hangs, because the machine starves. So this module never loads
a second model:

  - if the configured model is already resident, it is used;
  - if a DIFFERENT model is resident, that one is used instead, rather
    than evicting it and risking the other application that owns it;
  - only when nothing is resident at all is the configured model loaded.

It also never releases a model while a generation is in flight.

RESEARCH IS OFF THE REQUEST PATH
--------------------------------
A generation on this hardware takes tens of seconds. A request that waited
for one would feel broken. So research is QUEUED and run by a single
background worker, and the caller polls for the result. The deterministic
answer has already been returned by then.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid

from . import config, db, scope

# One worker, one job at a time. Two concurrent generations against one
# resident model is how this machine runs out of memory.
_queue: "queue.Queue[tuple[str, str, str, str, str, int | None]]" = queue.Queue()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()


# ----------------------------------------------------------------------
# Talking to Ollama
# ----------------------------------------------------------------------

def _get_json(path: str, timeout: float = 3.0):
    url = f"{config.OLLAMA_URL}{path}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace") or "{}")


def resident_models() -> list[str]:
    """The models currently held in memory by the local server."""
    try:
        data = _get_json("/api/ps", timeout=2.5)
    except Exception:
        return []
    names = []
    for entry in data.get("models") or []:
        name = entry.get("name") or entry.get("model")
        if name:
            names.append(name)
    return names


def installed_models() -> list[str]:
    try:
        data = _get_json("/api/tags", timeout=2.5)
    except Exception:
        return []
    names = []
    for entry in data.get("models") or []:
        name = entry.get("name") or entry.get("model")
        if name:
            names.append(name)
    return names


def pick_model() -> tuple[str | None, str]:
    """Choose the model to use, and say why.

    Returns (model, note). The note is published through the API so the
    user can see that the local model was chosen rather than imposed.
    """
    if config.LLM_MODE != "ollama":
        return None, "The local model is switched off in this install."
    resident = resident_models()
    if config.OLLAMA_MODEL in resident:
        return config.OLLAMA_MODEL, "The configured model is already resident."
    if resident:
        # Something is resident and it is not ours. Loading a second model
        # would starve the machine, so the resident one is used.
        return (resident[0],
                "A different local model was already resident, so that one "
                "was used. Loading a second model at the same time is not "
                "safe on this machine.")
    installed = installed_models()
    if config.OLLAMA_MODEL in installed:
        return config.OLLAMA_MODEL, "The configured local model was loaded on demand."
    if installed:
        return installed[0], "The configured local model was not installed, so an available one was used."
    return None, "No local model is installed."


def available() -> bool:
    model, _ = pick_model()
    return model is not None


# The status is cached, because /api/meta publishes it and the front-end
# asks for the metadata on every page load. Asking the local model server
# twice per page load is needless, and on a machine where it is not
# running each ask costs a connection timeout.
_status_cache: dict = {"at": 0.0, "value": None}


def status(max_age_s: float = 30.0) -> dict:
    now = time.time()
    cached = _status_cache.get("value")
    if cached is not None and (now - float(_status_cache.get("at") or 0)) < max_age_s:
        return dict(cached)
    value = _status_uncached()
    _status_cache["at"] = now
    _status_cache["value"] = dict(value)
    return value


def _status_uncached() -> dict:
    model, note = pick_model()
    return {
        "available": model is not None,
        "model": model,
        "mode": config.LLM_MODE,
        "resident": resident_models(),
        "installed": installed_models(),
        "note": note,
        "runs_locally": True,
    }


def generate(prompt: str, timeout: int | None = None,
              max_tokens: int | None = None) -> dict:
    """Ask the local model for one completion.

    Returns {ok, text, model, elapsed_ms, error}. A failure is a normal
    outcome, not an exception: the deterministic result stands.
    """
    model, note = pick_model()
    if model is None:
        return {"ok": False, "error": "no_model", "note": note, "text": ""}
    timeout = timeout or config.LLM_TIMEOUT_S
    payload = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": 0.3,
            "num_predict": int(max_tokens or config.LLM_RESEARCH_TOKENS),
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{config.OLLAMA_URL}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"http_{exc.code}", "text": "",
                "model": model, "elapsed_ms": int((time.time() - started) * 1000)}
    except Exception as exc:
        return {"ok": False, "error": f"unreachable: {exc}", "text": "",
                "model": model, "elapsed_ms": int((time.time() - started) * 1000)}
    text = (body.get("response") or "").strip()
    return {
        "ok": bool(text),
        "text": text,
        "model": model,
        "elapsed_ms": int((time.time() - started) * 1000),
        "error": None if text else "empty_response",
    }


# ----------------------------------------------------------------------
# Research jobs
# ----------------------------------------------------------------------

RESEARCH_PROMPT = (
    "You are the research note for a local personal and business concierge. "
    "Using ONLY the material below, write a short, concrete research note for "
    "the person who asked. Name the options, the trade-offs and what to check. "
    "Never invent a price, a supplier, a date or a fact that is not in the "
    "material. If the material is thin, say what is missing. "
    # The material is the Concierge's own demonstration dataset, so every
    # figure in it is a sample rather than a live quote. A note that quoted
    # those prices without saying so would be the single most misleading
    # thing this feature could do, so it is required in the first line.
    "IMPORTANT: every figure in the material below comes from the "
    "Concierge's local DEMONSTRATION dataset. They are sample values, not "
    "live provider quotes, and must not be presented as real prices. "
    "Begin your note with one sentence saying the figures are demonstration "
    "data from the Concierge's local dataset rather than live quotes, and "
    "say so again where you mention a price. "
    "Plain prose, at most 180 words, no headings."
)


def enqueue_research(request_id: str, account_id: str, kind: str, tier: str,
                     prompt: str, mode: str = "personal",
                     max_tokens: int | None = None) -> bool:
    """Queue a research note. Returns False when no model is available.

    The job row is written HERE, in the caller's thread, so that the
    caller can poll for it immediately - a job that only exists once the
    worker picks it up cannot be polled for, and a client that polls
    would see "unavailable" for work that is genuinely under way.
    """
    model, note = pick_model()
    if model is None:
        return False
    now = db.now_iso()
    db.execute(
        """
        INSERT INTO research_jobs (id, account_id, request_id, kind, mode,
                                   status, text, model, elapsed_ms,
                                   created_at, updated_at)
        VALUES (?, @account, ?, ?, ?, 'pending', NULL, ?, NULL, ?, ?)
        """,
        ("rj_" + uuid.uuid4().hex[:12], request_id, kind, mode, model,
         now, now),
    )
    _queue.put((request_id, account_id, kind, tier, prompt, max_tokens))
    _ensure_worker()
    return True


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(target=_run_worker, name="ac-research",
                                   daemon=True)
        _worker.start()


def _run_worker() -> None:
    while True:
        try:
            job = _queue.get(timeout=30)
        except queue.Empty:
            continue
        try:
            _run_job(*job)
        except Exception:
            pass
        finally:
            _queue.task_done()


def _run_job(request_id: str, account_id: str, kind: str, tier: str,
             prompt: str, max_tokens: int | None = None) -> None:
    # The worker thread carries its OWN scope, bound to the account the
    # job belongs to. Without it the job could not be written back, and
    # with a borrowed scope it could be written to the wrong account.
    token = scope.set_scope(account_id, kind, tier)
    try:
        _mark_job(request_id, "running", None, None, None)
        result = generate(RESEARCH_PROMPT + "\n\n" + prompt,
                          max_tokens=max_tokens)
        if result.get("ok"):
            _mark_job(request_id, "ready", result.get("text", ""),
                      result.get("model"), result.get("elapsed_ms"))
        else:
            _mark_job(request_id, "unavailable", None, result.get("model"),
                      result.get("elapsed_ms"))
    finally:
        scope.reset_scope(token)


def _mark_job(request_id: str, status: str, text: str | None,
              model: str | None, elapsed_ms: int | None) -> None:
    now = db.now_iso()
    db.execute(
        """
        UPDATE research_jobs SET status=?, text=?, model=?, elapsed_ms=?,
               updated_at=?
        WHERE account_id=@account AND request_id=?
        """,
        (status, text, model, elapsed_ms, now, request_id),
    )


def job_status(request_id: str) -> dict:
    row = db.query_one(
        "SELECT * FROM research_jobs WHERE account_id=@account AND request_id=?",
        (request_id,),
    )
    if row is None:
        return {"status": "unavailable", "text": "", "model": None,
                "elapsed_ms": None, "source": None}
    return {
        "status": row.get("status") or "pending",
        "text": row.get("text") or "",
        "model": row.get("model"),
        "elapsed_ms": row.get("elapsed_ms"),
        # Two things are true of this note at once and both are published:
        # it was WRITTEN by a local model on this machine, and what it
        # writes about is the Concierge's demonstration dataset. A client
        # that shows only one of the two would mislead the reader.
        "source": "local_model",
        "basis": "synthetic_demonstration",
        "demo_notice": (
            "This note was written by a local model on this machine from the "
            "Concierge's local demonstration dataset. The figures in it are "
            "sample values, not live provider quotes."
        ),
        "created_at": row.get("created_at"),
    }


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:12]}"
