"""ai/router.py — Lightweight Local Offline AI Proxy & Model Manager for Ollama (:11434)."""

import asyncio
import json
import os
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
import httpx

ai_router = APIRouter(prefix="/api/ai", tags=["Local AI"])

RECOMMENDED_MODELS: List[Dict[str, Any]] = [
    {
        "name": "qwen2.5:0.5b",
        "ram_est": "~400 MB",
        "size_est": "~400 MB",
        "tier": "Ultra Ringan",
        "desc": "Paling cepat di CPU i3-7100, sangat hemat RAM & mendukung Bahasa Indonesia untuk chat ringan.",
    },
    {
        "name": "llama3.2:1b",
        "ram_est": "~850 MB",
        "size_est": "~1.3 GB",
        "tier": "Ringan",
        "desc": "Model ringan Meta dengan respon cepat dan kualitas ringkasan/QA harian yang rapi.",
    },
    {
        "name": "qwen2.5:1.5b",
        "ram_est": "~1.1 GB",
        "size_est": "~986 MB",
        "tier": "Rekomendasi",
        "desc": "Keseimbangan terbaik kualitas penalaran, Bahasa Indonesia, & batas aman RAM 3.2 GB.",
    },
    {
        "name": "qwen2.5-coder:1.5b",
        "ram_est": "~1.1 GB",
        "size_est": "~986 MB",
        "tier": "Coding",
        "desc": "Khusus debugging kode, query SQL, Dockerfile, Nginx, dan skrip Bash.",
    },
    {
        "name": "gemma2:2b",
        "ram_est": "~1.6 GB",
        "size_est": "~1.6 GB",
        "tier": "Maksimal",
        "desc": "Batas aman maksimal untuk server 3.2 GB + zram (lebih lambat saat load pertama).",
    },
]


def _ollama_base_url() -> str:
    return (os.getenv("OLLAMA_URL") or "http://ollama:11434").rstrip("/")


@ai_router.get("/status")
async def get_ai_status() -> Dict[str, Any]:
    """Return Ollama reachability, installed models, currently loaded RAM models, and recommended presets."""
    base = _ollama_base_url()
    online = False
    version = None
    models: List[Dict[str, Any]] = []
    running: List[Dict[str, Any]] = []
    error = None

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            ver_res, tags_res, ps_res = await asyncio.gather(
                client.get(f"{base}/api/version"),
                client.get(f"{base}/api/tags"),
                client.get(f"{base}/api/ps"),
                return_exceptions=True,
            )
        if not isinstance(ver_res, Exception) and ver_res.status_code == 200:
            online = True
            version = (ver_res.json() or {}).get("version")
        elif isinstance(ver_res, Exception):
            error = str(ver_res)

        if not isinstance(tags_res, Exception) and tags_res.status_code == 200:
            online = True
            models = (tags_res.json() or {}).get("models", [])

        if not isinstance(ps_res, Exception) and ps_res.status_code == 200:
            running = (ps_res.json() or {}).get("models", [])
    except Exception as exc:
        error = str(exc)

    return {
        "status": "success",
        "data": {
            "online": online,
            "ollama_url": base,
            "version": version,
            "models": models,
            "running": running,
            "recommended": RECOMMENDED_MODELS,
            "openai_base_url": "http://ai.homelab/v1",
            "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "2m"),
            "error": error,
        },
    }


@ai_router.post("/chat")
async def stream_ai_chat(payload: Dict[str, Any]):
    """Stream NDJSON chat completion responses from local Ollama engine."""
    model = str((payload or {}).get("model") or "").strip()
    messages = (payload or {}).get("messages") or []
    if not model:
        raise HTTPException(status_code=400, detail="Model wajib dipilih.")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="Messages tidak boleh kosong.")

    temperature = float((payload or {}).get("temperature", 0.7))
    num_ctx = int((payload or {}).get("num_ctx", 2048))
    num_ctx = max(512, min(num_ctx, 4096))
    keep_alive = str((payload or {}).get("keep_alive") or "2m")

    req_body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "keep_alive": keep_alive,
        "options": {
            "num_ctx": num_ctx,
            "temperature": temperature,
        },
    }
    base = _ollama_base_url()

    async def _gen():
        timeout = httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", f"{base}/api/chat", json=req_body) as resp:
                    if resp.status_code >= 400:
                        raw_err = await resp.aread()
                        yield (
                            json.dumps({"error": raw_err.decode("utf-8", errors="replace") or f"HTTP {resp.status_code}"})
                            + "\n"
                        ).encode("utf-8")
                        return
                    async for line in resp.aiter_lines():
                        if line:
                            yield (line + "\n").encode("utf-8")
        except Exception as exc:
            yield (json.dumps({"error": str(exc)}) + "\n").encode("utf-8")

    return StreamingResponse(
        _gen(),
        media_type="application/x-ndjson",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )


@ai_router.post("/pull")
async def pull_ai_model(payload: Dict[str, Any]):
    """Stream model download/pull progress from Ollama."""
    model = str((payload or {}).get("model") or (payload or {}).get("name") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="Nama model wajib diisi (contoh: qwen2.5:1.5b).")

    base = _ollama_base_url()

    async def _gen():
        timeout = httpx.Timeout(connect=15.0, read=1800.0, write=30.0, pool=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "POST", f"{base}/api/pull", json={"name": model, "stream": True}
                ) as resp:
                    if resp.status_code >= 400:
                        raw_err = await resp.aread()
                        yield (
                            json.dumps({"error": raw_err.decode("utf-8", errors="replace") or f"HTTP {resp.status_code}"})
                            + "\n"
                        ).encode("utf-8")
                        return
                    async for line in resp.aiter_lines():
                        if line:
                            yield (line + "\n").encode("utf-8")
        except Exception as exc:
            yield (json.dumps({"error": str(exc)}) + "\n").encode("utf-8")

    return StreamingResponse(
        _gen(),
        media_type="application/x-ndjson",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )


@ai_router.post("/unload")
async def unload_ai_models(payload: Dict[str, Any] = None) -> Dict[str, Any]:
    """Immediately unload model(s) from RAM to free memory."""
    base = _ollama_base_url()
    target = str((payload or {}).get("model") or "").strip()
    unloaded: List[str] = []

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            targets = [target] if target else []
            if not targets:
                ps_res = await client.get(f"{base}/api/ps")
                if ps_res.status_code == 200:
                    targets = [m.get("name") for m in (ps_res.json() or {}).get("models", []) if m.get("name")]

            for name in targets:
                res = await client.post(
                    f"{base}/api/generate",
                    json={"model": name, "prompt": "", "keep_alive": 0, "stream": False},
                )
                if res.status_code < 400:
                    unloaded.append(name)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Gagal menghubungi Ollama: {exc}")

    return {"status": "success", "unloaded": unloaded, "count": len(unloaded)}


@ai_router.delete("/models/{model_name:path}")
async def delete_ai_model(model_name: str) -> Dict[str, Any]:
    """Delete an installed Ollama model from disk."""
    name = model_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama model tidak valid.")
    base = _ollama_base_url()
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.request("DELETE", f"{base}/api/delete", json={"name": name})
            if resp.status_code >= 400:
                raise HTTPException(status_code=resp.status_code, detail=resp.text)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Gagal menghubungi Ollama: {exc}")

    return {"status": "success", "deleted": name}
