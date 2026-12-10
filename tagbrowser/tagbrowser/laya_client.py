from __future__ import annotations

import asyncio
import json
import os
import shutil

from .tagger import TaggerError


class LayaClient:
    """Local Laya decision backend (no API key, no network after weights cache).

    Laya is an open-weights, non-generative decision model
    (convaiinnovations/laya). It is not imported in-process: this client drives
    a small ``laya-worker`` process over newline-delimited JSON on stdin/stdout.
    The worker is started on first use and kept warm for the whole indexing run
    (the model is loaded once, not per file), then closed by :meth:`aclose`, so
    its memory is released as soon as tagging finishes.
    """

    def __init__(
        self,
        command: str = "laya-worker",
        model: str = "convaiinnovations/laya",
        subfolder: str = "",
        device: str = "",
        finetuned: str = "",
    ):
        self.command = command or "laya-worker"
        self.model = model
        self.subfolder = subfolder
        self.device = device
        self.finetuned = finetuned
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def _start(self) -> None:
        if self._proc is not None:
            return
        exe = shutil.which(self.command)
        if exe is None and os.path.isabs(self.command):
            exe = self.command
        if exe is None or not os.path.exists(exe):
            raise TaggerError(
                f"Laya worker {self.command!r} not found -- install it "
                "(NixOS: custom.tagbrowser.laya.enable = true) or point "
                "laya_worker at its path."
            )
        env = dict(os.environ)
        # A tagbrowser fine-tuned checkpoint (a local dir) takes precedence over
        # the shared base model, and has no subfolder.
        if self.finetuned:
            env["LAYA_MODEL"] = os.path.expanduser(self.finetuned)
            env["LAYA_SUBFOLDER"] = ""
        else:
            env["LAYA_MODEL"] = self.model
            env["LAYA_SUBFOLDER"] = self.subfolder or ""
        env["LAYA_DEVICE"] = self.device or ""
        env.setdefault("USE_TF", "0")
        self._proc = await asyncio.create_subprocess_exec(
            exe,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=None,  # model-load logs/warnings stay visible on our stderr
            env=env,
        )

    async def _request(self, payload: dict) -> dict:
        """Send one JSON request to the worker and return its JSON reply."""
        async with self._lock:
            await self._start()
            proc = self._proc
            assert proc is not None and proc.stdin and proc.stdout
            try:
                proc.stdin.write((json.dumps(payload) + "\n").encode())
                await proc.stdin.drain()
                line = await proc.stdout.readline()
            except (BrokenPipeError, ConnectionResetError) as e:
                raise TaggerError(f"Laya worker exited unexpectedly: {e}") from e
            if not line:
                raise TaggerError(
                    "Laya worker closed its output (it may have crashed -- see "
                    "its stderr)."
                )
            try:
                reply = json.loads(line)
            except json.JSONDecodeError as e:
                raise TaggerError(f"Invalid reply from Laya worker: {line[:200]!r}") from e
            if not reply.get("ok"):
                raise TaggerError(f"Laya worker error: {reply.get('error', 'unknown error')}")
            return reply

    async def warmup(self) -> None:
        """Load the model now (downloading the weights on first ever run).

        Does not answer anything; use it to prefetch/verify the local model
        (e.g. `tagbrowser laya-prefetch`) so the first real indexing run isn't
        stalled by the download.
        """
        await self._request({"cmd": "warmup"})

    async def score_tags(
        self, state: str | dict, tags: list[tuple[str, str]]
    ) -> dict[str, float]:
        """Ask one ``noul`` (yes/no) question per tag in a single worker call."""
        if not tags:
            return {}
        questions = {
            name: {
                "type": "noul",
                "instructions": f"This file matches the tag '{name}': {description}",
            }
            for name, description in tags
        }
        # The worker answers one request at a time (single model, one device),
        # so concurrent files are serialised through this client's lock.
        reply = await self._request({"state": state, "questions": questions})
        answers = reply.get("answers", {})
        return {
            name: float(answers[name]["noul"])
            for name in questions
            if name in answers and "noul" in answers[name]
        }

    async def aclose(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=10)
        except (ProcessLookupError, asyncio.TimeoutError):
            proc.kill()
