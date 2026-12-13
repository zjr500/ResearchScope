from typing import Any, Literal
from pydantic import BaseModel, Field


class UserKeyVerifyRequest(BaseModel):
    api_key: str = Field(..., min_length=1, description="用户个人 API Key")
    openai_base_url: str | None = None
    vlm_model_name: str | None = None
    llm_model_name: str | None = None
    dashscope_base_http_api_url: str | None = None
    embedding_model_name: str | None = None


class TopicCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    parent_id: int | None = None
    description: str = Field(default="")
    research_focus: str = Field(default="")
    tags: list[str] = Field(default_factory=list)


class TopicUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    description: str | None = None
    research_focus: str | None = None
    tags: list[str] | None = None


class PaperMoveRequest(BaseModel):
    target_folder_id: int = Field(..., description="目标领域文件夹 ID")


class MainFigureUpdateRequest(BaseModel):
    page_num: int = Field(..., ge=1)
    bbox_1000: list[float] | None = Field(
        default=None,
        description="可选归一化裁剪框 [ymin, xmin, ymax, xmax] (0~1000)，不传则自动检测该页核心图形区域",
    )
    label: str = Field(default="Figure (手动指定主图)")
    caption: str = Field(default="")


class AcademicTranslationRequest(BaseModel):
    text: str = Field(..., min_length=1, description="用户在 PDF 阅读器中选中或输入的英文/学术文本")
    paper_id: int | None = None
    page_num: int | None = None


class QARequest(BaseModel):
    topic_id: int | None = None
    scope_type: Literal["single", "selected", "topic"] = "topic"
    paper_ids: list[int] = Field(default_factory=list)
    focus_page: int | None = None
    question: str = Field(..., min_length=1)
    top_k: int = Field(default=8, ge=2, le=20)


class ComparisonRequest(BaseModel):
    topic_id: int | None = None
    scope_type: Literal["selected", "topic"] = "topic"
    paper_ids: list[int] = Field(default_factory=list)
    focus_aspect: str = Field(
        default="基于9大统一语义字段全面比较研究问题、核心方法、模型架构、实验可比性、优势与局限性"
    )
