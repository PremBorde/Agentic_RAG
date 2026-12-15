from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator


class CalendarEventExtraction(BaseModel):
    summary: str = Field(..., min_length=1, max_length=300)
    start_time: str
    end_time: str
    description: str = Field(default="", max_length=1000)

    @field_validator("start_time", "end_time")
    @classmethod
    def _validate_iso_datetime(cls, v: str) -> str:
        datetime.fromisoformat(v)
        return v


class EmailActionParams(BaseModel):
    to: str = Field(..., min_length=3, max_length=254)
    subject: str = Field(default="Update", min_length=1, max_length=250)
    body: str = Field(default="", max_length=10000)

    @field_validator("to")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("Invalid email recipient format")
        return v.strip()


class TaskExtraction(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: str = Field(default="", max_length=1000)
    priority: Literal["low", "medium", "high"] = "medium"
    category: str = Field(default="general", max_length=64)


class RouterFallbackOutput(BaseModel):
    intent: Literal[
        "document_rag",
        "gmail",
        "calendar",
        "task",
        "memory",
        "web_search",
        "image_search",
        "general_knowledge",
    ]
    tool_name: Optional[str] = None
    query_or_arg: Optional[str] = None
