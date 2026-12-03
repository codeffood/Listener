from fastapi import APIRouter
from pydantic import BaseModel, Field
from typing import List
from core.settings import load_settings, save_settings

router = APIRouter(prefix="/api/settings", tags=["settings"])


class NasEntry(BaseModel):
    name: str = ""
    url: str = ""
    username: str = ""
    password: str = ""
    root: str = "/"


class Settings(BaseModel):
    min_segment_duration: float = Field(2.5, ge=0, le=60, allow_inf_nan=False)
    max_segment_duration: float = Field(12.0, gt=0, le=60, allow_inf_nan=False)
    repeat_count: int = 3
    pause_between_repeats: float = 0.8
    pause_between_segments: float = 1.2
    merge_threshold: float = Field(2.0, ge=0, le=10, allow_inf_nan=False)
    whisper_model: str = "base.en"
    split_by_punctuation: bool = False
    use_srt: bool = False
    end_padding: float = Field(0.15, ge=0, le=1, allow_inf_nan=False)
    vad_min_silence_ms: int = Field(300, ge=100, le=2000)
    seek_start_offset: float = Field(0.1, ge=0, le=0.5, allow_inf_nan=False)
    nas_list: List[NasEntry] = []


@router.get("")
def get_settings():
    return load_settings()


@router.post("")
def update_settings(settings: Settings):
    data = settings.model_dump()
    saved = save_settings(data)
    return saved
