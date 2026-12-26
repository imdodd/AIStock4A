"""个人 LLM 密钥接口：每个用户只读写自己的配置，永不回显明文。"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request

import admin_guard
import config_api
import llm_personal
from auth import current_owner

router = APIRouter(prefix="/api/llm-personal", tags=["llm-personal"])


def _owner(request: Request) -> str:
    if admin_guard.auth_mode(request) == "multi" and not getattr(request.state, "user", None):
        raise HTTPException(401, "请先登录后再配置个人密钥")
    return llm_personal.safe_owner(current_owner.get() or "default")


def _view(owner: str) -> dict:
    d = llm_personal.load(owner)
    import ai
    return {
        "configured": bool(d["api_key"] and d["base_url"] and d["model"]),
        "masked": config_api.mask(d["api_key"]),
        "base_url": d["base_url"],
        "model": d["model"],
        "global_configured": bool(ai.config()),
        "notice": "个人密钥仅本人可见，优先于系统默认通道；留空则沿用系统默认配置。",
    }


@router.post("/state")
def state(request: Request) -> dict:
    return {"code": 0, "data": _view(_owner(request))}


@router.post("/save")
def save(request: Request, payload: dict = Body(...)) -> dict:
    owner = _owner(request)
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    patch = payload.get("llm") if isinstance(payload.get("llm"), dict) else payload
    clear = payload.get("clear") or []
    if not isinstance(clear, list):
        raise HTTPException(400, "clear 必须是数组")
    if not isinstance(patch, dict):
        raise HTTPException(400, "llm 必须是对象")
    unknown = set(patch) - set(llm_personal.FIELDS)
    if unknown:
        raise HTTPException(400, f"不允许的字段：{','.join(sorted(unknown))}")
    try:
        llm_personal.save(owner, patch, [c.split(".")[-1] for c in clear if str(c).startswith("llm.")])
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"code": 0, "data": _view(owner), "message": "个人 LLM 密钥已保存"}


@router.post("/test")
def test(request: Request, payload: dict | None = Body(default=None)) -> dict:
    """用当前用户的个人密钥（或本次提交的临时配置）真调一次模型，不落盘、不回显密钥。"""
    owner = _owner(request)
    cur = llm_personal.load(owner)
    patch = (payload or {}).get("llm") if isinstance((payload or {}).get("llm"), dict) else (payload or {})
    cfg = dict(cur)
    for k in llm_personal.FIELDS:
        v = str(patch.get(k) or "").strip()
        if v:
            cfg[k] = v
    if not (cfg.get("api_key") and cfg.get("base_url") and cfg.get("model")):
        return {"code": 0, "data": {"ok": False, "reason": "请先填写完整的个人 base_url、model 与 api_key"}}
    if cfg["base_url"] != cur.get("base_url"):
        from config_api import _check_url
        _check_url("base_url", cfg["base_url"])
    try:
        from producers.llm_direct import chat
        r = chat(cfg, [{"role": "user", "content": "回复两个字：正常"}], timeout=20)
        text = str(r.get("content") or "").strip()
        return {"code": 0, "data": {"ok": bool(text), "model": cfg["model"],
                                    "reply": text[:40],
                                    "reason": "" if text else "模型返回为空"}}
    except Exception as e:                                # noqa: BLE001
        return {"code": 0, "data": {"ok": False, "reason": f"{type(e).__name__}: {str(e)[:160]}"}}
