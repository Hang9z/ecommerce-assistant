import time
import uuid
import json
from typing import Any

import httpx

from app.core.config import API_DIR, Settings
from app.models import CreativePlan, CreativePlanType
from app.services.model_settings import get_runtime_settings
from app.services.volcengine import VolcengineCredentialsError, parse_access_key_pair, signed_json_headers

# 自定义异常
class ImageGenerationNotConfiguredError(RuntimeError):
    pass
class ImageGenerationError(RuntimeError):
    pass


# 1 判断图片配置是否完整
def is_image_generation_configured(
      settings:Settings | None = None)->bool:
    settings=settings or get_runtime_settings()
    return bool(settings.image_provider
        and settings.image_base_url
        and settings.image_api_key
        and settings.image_model)

# 2 生成图片 - 入口方法
def generate_main_image_asset(creative_plan:CreativePlan,
    *,settings:Settings | None=None) -> dict[str,Any]:
    settings=settings or get_runtime_settings()
    # 1 参数校验
    # 校验图片大模型配置是否都存在
    if not is_image_generation_configured(settings):
        raise ImageGenerationNotConfiguredError("Image generation provider is not configured.")
    # 校验方案是不是图片方案
    if creative_plan.type != CreativePlanType.MAIN_IMAGE:
        raise ImageGenerationError("Only main image plans can generate image assets.")

    # 2 构建并且清洗 prompt，
    # 减少不可见字符和特殊货币符号导致接口解析失败
    prompt=_sanitize_image_prompt(_main_image_prompt(creative_plan))
    # 3 调用即梦接口创建图片任务，返回task_id
    task_id=_create_jimeng_image_task(prompt,settings)
    # 4 轮询jimeng图片任务
    result=_poll_jimeng_image_task(task_id, settings)

    # 5 提取jimeng图片URL临时地址
    image_url=_extract_jimeng_image_url(result)
    # 6 下载生成图片
    public_path=_download_generated_image(image_url)

    return {
        "provider": settings.image_provider,
        "model": settings.image_model,
        "size": settings.image_size,
        "prompt": prompt,"task_id": task_id,
        "source_url":image_url,"url":public_path,
        "created_at": int(time.time()),}

## 创建jimeng图片任务
def _create_jimeng_image_task(prompt:str, settings:Settings)->str:
    # 1024*1024 =》 1024  1024
    width,height=_parse_image_size(
                     settings.image_size)

    payload: dict[str, Any] = {
        "req_key": settings.image_model,
        "prompt": prompt,
        "use_pre_llm": True,#提示词增强
        "seed": -1,#每次随机生成
        "width":width,"height":height,}

    data = _post_jimeng_json(
        settings=settings,
        action="CVSync2AsyncSubmitTask",
        payload=payload,
        timeout=120,)

    task_id=_extract_jimeng_task_id(data)
    if not task_id:
        raise ImageGenerationError("Jimeng image response did not contain task_id.")
    return task_id

# 发送请求给即梦, 然后获得一个 task_id, 拿着 task_id 去另一个接口轮询查询完成情况
def _post_jimeng_json(*,settings:Settings,
         action:str, payload:dict[str,Any],
         timeout: int,) -> dict[str, Any]:
    try:
        # 从配置文件获取 access key 和 secret key, 调用方法生成签名
        access_key,secret_key=(parse_access_key_pair(settings.image_api_key))
    except VolcengineCredentialsError as exc:
        raise ImageGenerationNotConfiguredError(str(exc)) from exc

    base_url=(settings.image_base_url
              or "https://visual.volcengineapi.com")
    query={"Action":action,"Version":"2022-08-31"}
    # 去掉多余空格、换行
    body=json.dumps(payload, ensure_ascii=False,
           separators=(",", ":")).encode("utf-8")

    # 签名
    headers = signed_json_headers(
        access_key=access_key,
        secret_key=secret_key,
        method="POST",
        url=base_url,
        query=query,
        body=body
    )

    try:
        with httpx.Client(timeout=timeout) as client:
            response=client.post(
                base_url,
                params=query, # 放路径拼接的参数
                content=body, # 请求体中的参数
                headers=headers # 放签名
            )
            # 判断请求是否成功，根据状态码 200
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as exc:
        raise ImageGenerationError(_provider_error_detail(exc.response)) from exc
    except httpx.HTTPError as exc:
        raise ImageGenerationError(_http_error_detail("Jimeng image request failed", exc)) from exc
    except ValueError as exc:
        raise ImageGenerationError(f"Jimeng image response was not valid JSON: {exc}") from exc

    code = data.get("code")
    if code != 10000:
        raise ImageGenerationError(str(data)[:500])
    return data

# 轮询jimeng图片任务
def _poll_jimeng_image_task(task_id:str, settings:Settings)->dict[str,Any]:
    payload = {
        "req_key":settings.image_model,
        "task_id": task_id,
        "req_json": json.dumps(
              {"return_url": True},
                 ensure_ascii=False
        )
    }
    max_attempts = max(getattr(settings, "image_poll_max_attempts", 20) or 20, 1)
    interval = max(getattr(settings, "image_poll_interval_seconds", 5) or 5, 1)

    for _attempt in range(max_attempts):
        data = _post_jimeng_json(
            settings=settings,
            action="CVSync2AsyncGetResult",
            payload=payload,
            timeout=30,)

        status_value = _jimeng_status(data)
        if (status_value in {"done","succeeded","success",""}
                       and _extract_jimeng_image_url(data)):
            return data

        if status_value in {"failed","expired","not_found"}:
            raise ImageGenerationError(f"Jimeng image task ended with status: {status_value}")
        time.sleep(interval)
    raise ImageGenerationError("Jimeng image task timed out.")

# 下载生成图片
UPLOADS_DIR = API_DIR / "uploads"
GENERATED_IMAGES_DIR = UPLOADS_DIR / "generated"

def _download_generated_image(image_url:str)->str:
    GENERATED_IMAGES_DIR.mkdir(parents=True,exist_ok=True)
    filename = f"main-image-plan-{uuid.uuid4().hex}.png"
    output_path = GENERATED_IMAGES_DIR / filename

    # 将供应商临时 URL 下载到本地 uploads，
    try:
        with httpx.Client(timeout=120) as client:
            response = client.get(image_url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ImageGenerationError(_http_error_detail("Generated image download failed", exc)) from exc
    output_path.write_bytes(response.content)
    return f"/uploads/generated/{filename}"

# 提取jimeng任务id
def _extract_jimeng_task_id(data:dict[str,Any])->str:
    for container in (data.get("data"),data.get("Result"),
                      data.get("output"),data):
        if ( isinstance(container, dict)
             and isinstance(container.get("task_id"), str)):
            return container["task_id"]
    return ""

# jimeng状态
def _jimeng_status(data: dict[str, Any]) -> str:
    container = data.get("data")
    if isinstance(container, dict) and isinstance(container.get("status"), str):
        return container["status"].lower()
    if isinstance(data.get("status"), str):
        return data["status"].lower()
    return ""

# 提取jimeng图片URL
def _extract_jimeng_image_url(data: dict[str, Any]) -> str:
    containers = [data.get("data"), data.get("Result"), data.get("output"), data]
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("image_url", "url"):
            value = container.get(key)
            if isinstance(value, str) and value:
                return value
        for key in ("image_urls", "urls", "result_urls"):
            value = container.get(key)
            if isinstance(value, list) and value and isinstance(value[0], str):
                return value[0]
        binary_data = container.get("binary_data_base64")
        if isinstance(binary_data, list) and binary_data:
            raise ImageGenerationError("Jimeng returned base64 image data; set return_url=true.")
    return ""

# 主流程图片prompt
def _main_image_prompt(creative_plan: CreativePlan) -> str:
    content = creative_plan.content or {}
    image_prompt = content.get("image_prompt", "").strip()
    prompt_parts = [
        f"电商商品主图，方案标题：{creative_plan.title}",
        f"主文案：{content.get('headline', '')}",
        f"副文案：{content.get('sub_headline', '')}",
        f"画面布局：{content.get('layout', '')}",
        f"视觉重点：{content.get('visual_focus', '')}",
        "干净背景，商品主体清晰，商业摄影质感，适合电商首图。", ]
    # 用户自定义提示词
    if image_prompt:
        prompt_parts.append(f"额外要求：{image_prompt}")

    return "\n".join(part for part in prompt_parts if part.strip())

def _sanitize_image_prompt(prompt: str) -> str:
    """清洗图片prompt，统一主流程中的格式、默认值和异常边界。"""
    # 按“输入归一化 → 业务校验 → 状态或持久化”推进，异常不得留下半完成结果。
    replacements = {
        "\u00a5": "yuan",
        "\uffe5": "yuan",
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2028": "\n",
        "\u2029": "\n",
    }
    for old, new in replacements.items():
        prompt = prompt.replace(old, new)

    return "".join(
        char for char in prompt if char in {"\n", "\t"} or ord(char) >= 32
    ).strip()

def _parse_image_size(size: str) -> tuple[int, int]:
    """解析图片size，统一主流程中的格式、默认值和异常边界。"""
    # 按“输入归一化 → 业务校验 → 状态或持久化”推进，异常不得留下半完成结果。
    normalized = size.replace("*", "x").lower()
    parts = normalized.split("x", 1)
    if len(parts) != 2:
        return 1328, 1328
    try:
        width = int(parts[0])
        height = int(parts[1])
    except ValueError:
        return 1328, 1328
    return max(width, 1), max(height, 1)

def _provider_error_detail(response: httpx.Response) -> str:
    """供应商错误详情，统一主流程中的格式、默认值和异常边界。"""
    try:
        data = response.json()
    except ValueError:
        return response.text[:500]
    return str(data)[:500]

def _http_error_detail(message: str, exc: httpx.HTTPError) -> str:
    """HTTP错误详情，统一主流程中的格式、默认值和异常边界。"""
    return f"{message}: {type(exc).__name__}: {exc}"
