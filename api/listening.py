"""Independent listening plan; saving it never rewrites NAS/general settings."""
import json
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from core.storage import write_json

router = APIRouter(prefix="/api/listening", tags=["listening"])
PLAN_PATH = Path("data/listening-plan.json")
_lock = threading.Lock()


class ListeningRound(BaseModel):
    mode: Literal["blind", "cloze", "full"]
    speed: float = Field(1.0, ge=0.5, le=2.0, allow_inf_nan=False)
    repeats: int = Field(1, ge=1, le=10)


class ListeningPlan(BaseModel):
    rounds: list[ListeningRound] = Field(default_factory=lambda: [
        ListeningRound(mode="blind", speed=0.8, repeats=3),
        ListeningRound(mode="cloze"),
        ListeningRound(mode="full"),
    ], min_length=1, max_length=10)
    auto_next: bool = True
    difficulty: Literal["easy", "medium", "hard", "all"] = "medium"
    sentence_pause: float = Field(4.0, ge=0, le=30, allow_inf_nan=False)


@router.get("/plan")
def get_plan():
    with _lock:
        if PLAN_PATH.exists():
            # Validate persisted metadata as well as requests.
            return ListeningPlan.model_validate(json.loads(PLAN_PATH.read_text(encoding="utf-8")))
        return ListeningPlan()


@router.put("/plan")
def save_plan(plan: ListeningPlan):
    with _lock:
        write_json(PLAN_PATH, plan.model_dump())
    return plan