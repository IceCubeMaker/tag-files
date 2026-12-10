from __future__ import annotations

import os

from .config import Config


class TaggerError(RuntimeError):
    """A decision backend failed: network/API error, local model error, etc."""


def model_sig(config: Config, backend: str) -> str:
    """A short identifier of the model a backend would use right now.

    Recorded when a pair is evaluated; if it later differs, the model changed
    (a local Laya fine-tune was enabled/replaced, a different model chosen, …)
    and previously rejected pairs should be re-scanned. For hosted APIs the
    model can change server-side without notice, so this only catches explicit
    config changes -- documented as such.
    """
    backend = (backend or "jev").strip().lower()
    if backend == "laya":
        ft = (config.laya_finetuned or "").strip()
        if ft:
            path = os.path.expanduser(ft)
            stamp = ""
            try:
                stamp = str(os.path.getmtime(os.path.join(path, "model.safetensors")))
            except OSError:
                pass
            return f"laya-ft:{path}:{stamp}"
        return f"laya-base:{config.laya_model}:{config.laya_subfolder}"
    if backend == "openrouter":
        return f"openrouter:{config.openrouter_model}"
    return f"jev:{config.model}"


def backend_usable(config: Config, backend: str) -> bool:
    """Whether this backend can run at all right now (has what it needs).

    Used both for the global default and for a tag that overrides its backend:
    a Jev/OpenRouter tag with no key is simply skipped rather than erroring on
    every file.
    """
    backend = (backend or "jev").strip().lower()
    if backend == "laya":
        return True  # local; no key/network needed
    if backend == "jev":
        return bool(config.api_key or os.environ.get("TYPESAFE_API_KEY"))
    if backend == "openrouter":
        return bool(config.openrouter_api_key or os.environ.get("OPENROUTER_API_KEY"))
    return False


def make_client(config: Config, backend: str | None = None):
    """Return a decision backend client.

    Defaults to ``config.backend`` but an explicit ``backend`` overrides it, so
    a single tag can pick its own (see ``Tag.backend``). All backends expose
    ``async score_tags(state, tags) -> {tag: probability}`` and ``async
    aclose()``:

    - ``"jev"``  -- TypeSafe's hosted Jev API (``JevClient``, needs an API key).
    - ``"openrouter"`` -- the same Jev engine via OpenRouter's Decisions API
      (``OpenRouterJevClient``, needs an OpenRouter key; model
      ``~typesafe/jev-latest``).
    - ``"laya"`` -- the local open-weights Laya model via its worker process
      (``LayaClient``, no key, no network after the weights are cached).
    """
    backend = (backend or config.backend or "jev").strip().lower()
    if backend == "laya":
        from .laya_client import LayaClient

        return LayaClient(
            command=config.laya_worker,
            model=config.laya_model,
            subfolder=config.laya_subfolder,
            device=config.laya_device,
            finetuned=config.laya_finetuned,
        )
    if backend == "openrouter":
        from .openrouter_client import DEFAULT_MODEL, OpenRouterJevClient

        return OpenRouterJevClient(
            model=config.openrouter_model or DEFAULT_MODEL,
            api_key=config.openrouter_api_key or None,
        )
    if backend == "jev":
        from .jev_client import JevClient

        return JevClient(model=config.model, api_key=config.api_key or None)
    raise TaggerError(
        f"Unknown backend {config.backend!r} (expected 'jev', 'openrouter' or 'laya')"
    )
