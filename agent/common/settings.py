"""图包公共配置基类：抽出各图共用的环境变量字段与 DSN 组装逻辑。

各图包只需声明自己特有的字段（如 music 的 MUSIC_*）与 .env 查找策略，
重复的 LLM_* / AP_* 字段、database_dsn 组装统一在这里维护。

依赖方向：common 不 import article / music；由各图包继承本基类。
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from pydantic import Field
from pydantic_settings import BaseSettings

from .logger import logger

# 图包根目录（agent/），默认 CA 证书与图包放在一起，容器/本地路径一致。
AGENT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CA_CERT = "root.crt"


def find_env_file(start: Path, extra: tuple[Path, ...] = ()) -> str | None:
    """从 start 所在目录向上找最近的 .env；找不到再依次尝试 extra。

    Agent Server 容器里向上没有 .env，返回 None，完全依赖容器环境变量。
    """
    for parent in start.parents:
        candidate = parent / ".env"
        if candidate.is_file():
            return str(candidate)
    for candidate in extra:
        if candidate.is_file():
            return str(candidate)
    return None


def build_database_dsn(
    *,
    url: str = "",
    host: str = "",
    port: str = "5432",
    name: str = "",
    user: str = "",
    password: str = "",
    sslmode: str = "",
) -> str:
    """组装 psycopg 可用 DSN；关键项缺失返回空串（调用方降级到内存）。

    显式 DSN 优先；分散变量组装时对 user/password/dbname 做百分号编码。
    """
    explicit = url.strip()
    if explicit:
        return explicit
    if not (host.strip() and user.strip() and name.strip()):
        return ""
    creds = (
        f"{quote(user, safe='')}:{quote(password, safe='')}@"
        if password
        else f"{quote(user, safe='')}@"
    )
    dsn = f"postgresql://{creds}{host}:{port.strip() or '5432'}/{quote(name, safe='')}"
    if sslmode.strip():
        dsn += f"?sslmode={quote(sslmode, safe='')}"
    return dsn


def resolve_tls_verify(
    settings: BaseSettings, *, extra_dirs: tuple[Path, ...] | Path = ()
) -> bool | str:
    """把 LLM TLS 配置解析为 httpx verify 参数。

    - LLM_TLS_VERIFY=false：显式关闭校验（返回 False），仅本地代理调试用；
    - LLM_CA_CERT 非空：按候选路径查找证书，找到返回其绝对路径；找不到直接
      报错，避免静默降级成"不校验"；
    - LLM_CA_CERT 为空且校验开启：返回 True，走系统 CA。

    相对路径依次在 图包根目录、工程根目录、extra_dirs、当前工作目录查找。

    extra_dirs 允许直接传单个 Path（`(p)` 少写逗号的常见笔误会导致 Path
    不可迭代），这里统一规范化成 tuple，避免加载期抛 TypeError。
    """
    if isinstance(extra_dirs, (str, Path)):
        extra_dirs = (Path(extra_dirs),)

    if not settings.LLM_TLS_VERIFY:
        logger.warning(
            "[llm] TLS 证书校验被显式关闭（LLM_TLS_VERIFY=false），仅限本地代理调试"
        )
        return False

    configured = settings.LLM_CA_CERT.strip()
    if configured:
        path = Path(configured).expanduser()
        candidates = (
            [path]
            if path.is_absolute()
            else [
                AGENT_DIR / path,
                AGENT_DIR.parent / path,
                *(directory / path for directory in extra_dirs),
                Path.cwd() / path,
            ]
        )
        for candidate in candidates:
            if candidate.is_file():
                logger.info(f"[llm] TLS 校验已开启，使用 CA 证书：{candidate}")
                return str(candidate)
        searched = "、".join(str(candidate) for candidate in candidates)
        raise RuntimeError(
            f"LLM_CA_CERT={configured!r} 找不到证书文件（已查找：{searched}）；"
            "请修正路径，或设 LLM_CA_CERT= 改用系统 CA"
        )

    logger.info("[llm] TLS 校验已开启，使用系统 CA 证书")
    return True


class BaseGraphSettings(BaseSettings):
    """各图共用的配置字段；子类补充业务字段并指定 model_config.env_file。"""

    # ---- LLM ----
    LLM_BASE_URL: str = "https://llm.alsoapp.com/v1"
    LLM_API_KEY: str = ""
    LLM_MODEL: str = "aim-1"
    LLM_RETRIES: int = Field(default=2, ge=0, le=10)
    # 重试总时限（秒）：单次 invoke 从开始重试到放弃的硬上限，避免一个坏请求
    # 把工作线程占满十几分钟（读超时 300s × 3 次 = 900s 是不可接受的）。
    LLM_RETRY_DEADLINE: float = Field(default=180.0, gt=0)
    # 退避参数：full jitter，实际等待 = uniform(0, min(MAX, BASE * 2**attempt))。
    LLM_RETRY_BASE_DELAY: float = Field(default=1.0, ge=0)
    LLM_RETRY_MAX_DELAY: float = Field(default=20.0, ge=0)
    # 推理模型把 max_tokens 吃光时，自动关思考重试一次（enable_thinking=false）。
    # 网关不认这个字段（400 invalid request）时置 false。
    LLM_THINKING_FALLBACK: bool = True
    # JSON 解析失败时把错误回灌给模型修复一次（OutputFixingParser 式）。
    LLM_JSON_REPAIR: bool = True
    # TLS 校验：默认开启。默认 CA 为图包根目录下的 root.crt（企业自签网关），
    # 设 LLM_TLS_VERIFY=false 可显式关闭，设 LLM_CA_CERT= 可改用系统 CA。
    LLM_TLS_VERIFY: bool = True
    LLM_CA_CERT: str = DEFAULT_CA_CERT
    # 读超时（秒）：有限值，避免 LLM 服务端挂起时永久阻塞工作线程。
    LLM_READ_TIMEOUT: float = Field(default=300.0, gt=0)
    # 单次输出上限。网关默认值只有 ~1k token，多平台版本（7 个平台、6000+ 字）
    # 会被静默截断成非法 JSON；网关硬上限是 16384，超出直接 400，所以卡死这个值。
    LLM_MAX_TOKENS: int = Field(default=16384, gt=0, le=16384)

    # ---- Checkpointer（Aegra Server 会注入自己的实现）----
    AP_DATABASE_URL: str = ""
    AP_PG_HOST: str = ""
    AP_PG_PORT: str = "5432"
    AP_PG_NAME: str = ""
    AP_PG_USER: str = ""
    AP_PG_PASSWORD: str = ""
    AP_PG_SSLMODE: str = ""
    AP_CHECKPOINT_SQLITE: str = ""

    @property
    def database_dsn(self) -> str:
        return build_database_dsn(
            url=self.AP_DATABASE_URL,
            host=self.AP_PG_HOST,
            port=self.AP_PG_PORT,
            name=self.AP_PG_NAME,
            user=self.AP_PG_USER,
            password=self.AP_PG_PASSWORD,
            sslmode=self.AP_PG_SSLMODE,
        )
