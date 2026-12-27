import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

load_dotenv(ENV_FILE, override=False)


@dataclass
class UserApiConfig:
    """用户自带的个人 API 配置（BYOK：仅在当前用户请求或后台解析任务上下文中有效，不写入共享配置）。"""

    api_key: str = ""
    openai_base_url: str = ""
    vlm_model_name: str = ""
    llm_model_name: str = ""
    dashscope_base_http_api_url: str = ""
    embedding_model_name: str = ""


_user_api_ctx: ContextVar[UserApiConfig | None] = ContextVar("user_api_ctx", default=None)


@contextmanager
def bind_user_api_config(cfg: UserApiConfig | None) -> Iterator[None]:
    token = _user_api_ctx.set(cfg)
    try:
        yield
    finally:
        _user_api_ctx.reset(token)


def get_bound_user_api_config() -> UserApiConfig | None:
    return _user_api_ctx.get()


@dataclass
class AppSettings:
    dashscope_api_key: str = ""
    openai_base_url: str = "https://llm-lfb9k38zo9uqwied.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    vlm_model_name: str = "deepseek-v4.1-flash-1017"
    llm_model_name: str = "deepseek-v4.1-flash-1214"
    dashscope_base_http_api_url: str = "https://llm-lfb9k38zo9uqwied.cn-beijing.maas.aliyuncs.com/api/v1"
    embedding_model_name: str = "qwen3.7-text-embedding"
    max_vlm_pages_per_paper: int = 0
    smart_vlm_key_pages: int = 0
    pdf_render_dpi: int = 150
    main_figure_dpi: int = 220
    storage_dir: Path = BASE_DIR / "storage"
    db_path: Path = BASE_DIR / "storage" / "research_platform.db"

    @property
    def pdf_dir(self) -> Path:
        path = self.storage_dir / "pdfs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def page_img_dir(self) -> Path:
        path = self.storage_dir / "pages"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def main_figure_dir(self) -> Path:
        """单独保存每篇论文核心主图的独立文件夹。"""
        path = self.storage_dir / "main_figures"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def crop_img_dir(self) -> Path:
        """保存用户在 PDF 阅读器中矩形框选裁剪区域的文件夹。"""
        path = self.storage_dir / "crops"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def has_api_key(self) -> bool:
        return bool(self.get_effective_api_key())

    def get_effective_api_key(self) -> str:
        ctx = _user_api_ctx.get()
        if ctx and ctx.api_key.strip():
            return ctx.api_key.strip()
        return (self.dashscope_api_key or os.getenv("DASHSCOPE_API_KEY", "")).strip()

    def get_effective_openai_base_url(self) -> str:
        ctx = _user_api_ctx.get()
        if ctx and ctx.openai_base_url.strip():
            return ctx.openai_base_url.strip()
        return self.openai_base_url

    def get_effective_vlm_model(self) -> str:
        ctx = _user_api_ctx.get()
        if ctx and ctx.vlm_model_name.strip():
            return ctx.vlm_model_name.strip()
        return self.vlm_model_name

    def get_effective_llm_model(self) -> str:
        ctx = _user_api_ctx.get()
        if ctx and ctx.llm_model_name.strip():
            return ctx.llm_model_name.strip()
        return self.llm_model_name

    def get_effective_dashscope_url(self) -> str:
        ctx = _user_api_ctx.get()
        if ctx and ctx.dashscope_base_http_api_url.strip():
            return ctx.dashscope_base_http_api_url.strip()
        return self.dashscope_base_http_api_url

    def get_effective_embedding_model(self) -> str:
        ctx = _user_api_ctx.get()
        if ctx and ctx.embedding_model_name.strip():
            return ctx.embedding_model_name.strip()
        return self.embedding_model_name


def load_settings_from_env() -> AppSettings:
    storage_dir = Path(os.getenv("PLATFORM_STORAGE_DIR", str(BASE_DIR / "storage")))
    storage_dir.mkdir(parents=True, exist_ok=True)
    db_path = Path(os.getenv("PLATFORM_DB_PATH", str(storage_dir / "research_platform.db")))
    return AppSettings(
        dashscope_api_key=os.getenv("DASHSCOPE_API_KEY", "").strip(),
        openai_base_url=os.getenv(
            "OPENAI_COMPATIBLE_BASE_URL",
            "https://llm-lfb9k38zo9uqwied.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        ).strip(),
        vlm_model_name=os.getenv("VLM_MODEL_NAME", "deepseek-v4.1-flash-1017").strip(),
        llm_model_name=os.getenv("LLM_MODEL_NAME", "deepseek-v4.1-flash-1214").strip(),
        dashscope_base_http_api_url=os.getenv(
            "DASHSCOPE_BASE_HTTP_API_URL",
            "https://llm-lfb9k38zo9uqwied.cn-beijing.maas.aliyuncs.com/api/v1",
        ).strip(),
        embedding_model_name=os.getenv("EMBEDDING_MODEL_NAME", "qwen3.7-text-embedding").strip(),
        max_vlm_pages_per_paper=int(os.getenv("MAX_VLM_PAGES_PER_PAPER", "0")),
        smart_vlm_key_pages=int(os.getenv("SMART_VLM_KEY_PAGES", "0")),
        pdf_render_dpi=int(os.getenv("PDF_RENDER_DPI", "150")),
        main_figure_dpi=int(os.getenv("MAIN_FIGURE_DPI", "220")),
        storage_dir=storage_dir,
        db_path=db_path,
    )


settings = load_settings_from_env()
