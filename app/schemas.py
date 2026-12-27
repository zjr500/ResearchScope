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
    target_lang: str = Field(default="auto", description="auto | zh | en | bilingual")


class QARequest(BaseModel):
    topic_id: int | None = None
    scope_type: Literal["single", "selected", "topic"] = "topic"
    paper_ids: list[int] = Field(default_factory=list)
    focus_page: int | None = None
    question: str = Field(..., min_length=1)
    include_notes: bool = False
    reset_history: bool = False
    top_k: int = Field(default=8, ge=2, le=20)


class ComparisonRequest(BaseModel):
    topic_id: int | None = None
    scope_type: Literal["selected", "topic"] = "topic"
    paper_ids: list[int] = Field(default_factory=list)
    focus_aspect: str = Field(
        default="基于9大统一语义字段全面比较研究问题、核心方法、模型架构、实验可比性、优势与局限性"
    )
    force_refresh: bool = False


NoteSourceType = Literal["manual", "selection", "qa", "comparison"]


class NoteCreateRequest(BaseModel):
    title: str = Field(default="")
    content_markdown: str = Field(default="")
    source_type: NoteSourceType = "manual"
    selection_mode: Literal["", "text", "rect"] = ""
    topic_id: int | None = None
    paper_id: int | None = None
    paper_ids: list[int] = Field(default_factory=list)
    page_num: int | None = Field(default=None, ge=1)
    selected_text: str = Field(default="")
    question: str = Field(default="")
    crop_image_url: str = Field(default="")
    bbox_1000: list[float] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class NoteUpdateRequest(BaseModel):
    title: str | None = None
    content_markdown: str | None = None
    topic_id: int | None = None
    paper_id: int | None = None
    page_num: int | None = None
    tags: list[str] | None = None


class NoteQARequest(BaseModel):
    question: str = Field(..., min_length=1)
    topic_id: int | None = None
    note_ids: list[int] = Field(default_factory=list)
    include_paper_evidence: bool = True
    top_k: int = Field(default=6, ge=1, le=20)


class PaperCropRequest(BaseModel):
    page_num: int = Field(..., ge=1)
    bbox_1000: list[float] = Field(
        ...,
        min_length=4,
        max_length=4,
        description="归一化裁剪区域 [ymin, xmin, ymax, xmax] (0~1000)",
    )


class RegionActionRequest(BaseModel):
    paper_id: int
    page_num: int = Field(..., ge=1)
    bbox_1000: list[float] = Field(..., min_length=4, max_length=4)
    action: Literal["translate", "explain"] = "explain"
    crop_image_url: str = Field(default="")
    extracted_text: str = Field(default="")


class HighlightCreateRequest(BaseModel):
    page_num: int = Field(..., ge=1)
    selection_mode: Literal["text", "rect"] = "text"
    selected_text: str = Field(default="")
    rects: list[list[float]] = Field(
        default_factory=list,
        description="归一化矩形列表 [[x, y, w, h], ...] (0~1)",
    )
    color: str = Field(default="amber")
    note_id: int | None = None


RelationCategory = Literal["evolution", "comparison", "complement", "association"]


class GraphRebuildRequest(BaseModel):
    use_llm: bool = True
    min_strength: float = Field(default=0.35, ge=0.0, le=1.0)


class PaperRelationCreateRequest(BaseModel):
    source_paper_id: int
    target_paper_id: int
    relation_category: RelationCategory = "association"
    relation_label: str = Field(default="语义相关", min_length=1, max_length=40)
    is_directed: bool = False
    strength: float = Field(default=0.75, ge=0.0, le=1.0)
    rationale: str = Field(default="")
    evidence_page: int | None = Field(default=None, ge=1)
    evidence_snippet: str = Field(default="")


class PaperRelationUpdateRequest(BaseModel):
    source_paper_id: int | None = None
    target_paper_id: int | None = None
    relation_category: RelationCategory | None = None
    relation_label: str | None = Field(default=None, min_length=1, max_length=40)
    is_directed: bool | None = None
    strength: float | None = Field(default=None, ge=0.0, le=1.0)
    rationale: str | None = None
    evidence_page: int | None = Field(default=None, ge=1)
    evidence_snippet: str | None = None
