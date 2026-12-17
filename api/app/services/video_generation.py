import time
import uuid
import json
from typing import Any

import httpx

from app.core.config import API_DIR, Settings
from app.models import CreativePlan, CreativePlanType
from app.services.model_settings import get_runtime_settings
from app.services.volcengine import VolcengineCredentialsError, parse_access_key_pair, signed_json_headers

class VideoGenerationNotConfiguredError(RuntimeError):
    pass
class VideoGenerationError(RuntimeError):
    pass

GENERATED_VIDEOS_DIR = API_DIR / "uploads" / "generated-videos"

# 判断视频生成任务configured
def is_video_configured(
        settings:Settings | None=None)->bool:
    settings = settings or get_runtime_settings()
    return bool(settings.video_provider
        and settings.video_base_url
        and settings.video_api_key
        and settings.video_model)

# 生成视频素材-入口方法
def generate_video_asset(
    creative_plan:CreativePlan,
    *,settings:Settings | None =None,
) -> dict[str, Any]:
    settings=settings or get_runtime_settings()
    if not is_video_configured(settings):
        raise VideoGenerationNotConfiguredError("Video generation provider is not configured.")
    if (creative_plan.type!=
              CreativePlanType.VIDEO_SCRIPT):
        raise VideoGenerationError("Only video script plans can generate video assets.")

    prompt = _sanitize_video_prompt(
                _video_prompt(creative_plan))
    task_id = create_jimeng_video_task(prompt, settings, creative_plan.content)
    result = poll_jimeng_video_task(task_id, settings)
    video_url = _extract_jimeng_video_url(result)
    public_path=_download_generated_video(video_url)

    # 视频生成保留 workflow 元数据
    workflow = _video_workflow(creative_plan)
    return {"provider": settings.video_provider,
        "model": settings.video_model,
        "size": settings.video_size,
        "duration": settings.video_duration,
        "prompt": prompt,
        "workflow": workflow,
        "task_id": task_id,
        "source_url": video_url,
        "url": public_path,
        "created_at": int(time.time()),}

# 创建jimeng视频任务
def create_jimeng_video_task(
    prompt:str, settings:Settings,
    content: dict[str, Any] | None = None) -> str:
    # 当前配置的即梦 3.0 720P 模型是文生视频模型，不接受参考图输入。
    # 如果脚本里带有参考图，直接拒绝，避免把图片字段静默丢弃后生成错误内容。
    if isinstance(content, dict) and _string_list(content.get("reference_images")):
        raise VideoGenerationError(
            "即梦文生视频模型暂不支持参考图输入（reference_images），请使用纯文生视频脚本。"
        )
    payload = {
        "req_key": settings.video_model,
        "prompt": prompt,
        "seed": -1,
        "frames": _duration_to_frames(
                     settings.video_duration),
        "aspect_ratio": _aspect_ratio_from_size(
                        settings.video_size),}

    data = _post_jimeng_video_json(
        settings=settings,
        action="CVSync2AsyncSubmitTask",
        payload=payload,
        timeout=120,)
    task_id=_extract_jimeng_task_id(data)
    if not task_id:
        raise VideoGenerationError("Jimeng video response did not contain task_id.")
    return task_id

# 发送jimeng生成视频
def _post_jimeng_video_json(
    *,settings:Settings,
    action:str,payload:dict[str,Any],
    timeout:int,) -> dict[str,Any]:
    try:
        access_key,secret_key=(
          parse_access_key_pair(settings.video_api_key))
    except VolcengineCredentialsError as exc:
        raise VideoGenerationNotConfiguredError(str(exc)) from exc

    base_url = (settings.video_base_url
                or "https://visual.volcengineapi.com")
    query={"Action":action, "Version":"2022-08-31"}
    body = json.dumps(payload, ensure_ascii=False,
                separators=(",", ":")).encode("utf-8")

    headers = signed_json_headers(
        access_key=access_key,
        secret_key=secret_key,
        method="POST", url=base_url,
        query=query, body=body,)
    try:
        with httpx.Client(timeout=timeout) as client:
            response=client.post(base_url,params=query,
                        content=body,headers=headers)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as exc:
        raise VideoGenerationError(_provider_error_detail(exc.response)) from exc
    except httpx.HTTPError as exc:
        raise VideoGenerationError(_http_error_detail("Jimeng video request failed", exc)) from exc
    except ValueError as exc:
        raise VideoGenerationError(f"Jimeng video response was not valid JSON: {exc}") from exc

    code = data.get("code")
    if code != 10000:
        raise VideoGenerationError(str(data)[:500])
    return data

# 轮询jimeng视频任务
def poll_jimeng_video_task(task_id:str,
             settings:Settings) -> dict[str,Any]:
    max_attempts=max(getattr(settings, "video_poll_max_attempts", 90) or 90, 1)
    interval=max(getattr(settings, "video_poll_interval_seconds", 10) or 10, 1)
    payload = {"req_key": settings.video_model,
               "task_id": task_id}

    for _attempt in range(max_attempts):
        data = _post_jimeng_video_json(
            settings=settings,
            action="CVSync2AsyncGetResult",
            payload=payload,timeout=30,)

        status_value = _jimeng_status(data)
        if (status_value in {"done","succeeded","success",""}
                  and _extract_jimeng_video_url(data)):
            return data
        if status_value in {"failed","expired","not_found"}:
            raise VideoGenerationError(f"Jimeng video task ended with status: {status_value}")
        time.sleep(interval)
    raise VideoGenerationError("Jimeng video task timed out.")

# 下载生成视频
def _download_generated_video(video_url:str)->str:
    GENERATED_VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"video-plan-{uuid.uuid4().hex}.mp4"
    output_path = GENERATED_VIDEOS_DIR / filename
    try:
        with httpx.Client(timeout=180) as client:
            response = client.get(video_url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise VideoGenerationError(_http_error_detail("Generated video download failed", exc)) from exc
    output_path.write_bytes(response.content)
    return f"/uploads/generated-videos/{filename}"


##############################################################
# 提取jimeng任务id
def _extract_jimeng_task_id(data: dict[str, Any]) -> str:
    for container in (data.get("data"), data.get("Result"), data.get("output"), data):
        if isinstance(container, dict) and isinstance(container.get("task_id"), str):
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

# 提取jimeng视频URL
def _extract_jimeng_video_url(data: dict[str, Any]) -> str:
    containers = [data.get("data"), data.get("Result"), data.get("output"), data]
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("video_url", "url"):
            value = container.get(key)
            if isinstance(value, str) and value:
                return value
        for key in ("video_urls", "urls", "result_urls"):
            value = container.get(key)
            if isinstance(value, list) and value and isinstance(value[0], str):
                return value[0]
    return ""

# 处理视频时长
def _duration_to_frames(duration: int) -> int:
    """durationtoframes，统一主流程中的格式、默认值和异常边界。"""
    if duration not in {5, 10}:
        raise VideoGenerationError("即梦720P文生视频仅支持5秒或10秒。")
    return 24 * duration + 1

# aspect比率fromsize
def _aspect_ratio_from_size(size: str) -> str:
    """aspect比率fromsize，统一主流程中的格式、默认值和异常边界。"""
    # 按“输入归一化 → 业务校验 → 状态或持久化”推进，异常不得留下半完成结果。
    normalized = size.replace("*", "x").lower()
    parts = normalized.split("x", 1)
    if len(parts) != 2:
        return "16:9"
    try:
        width = int(parts[0])
        height = int(parts[1])
    except ValueError:
        return "16:9"
    if width <= 0 or height <= 0:
        return "16:9"
    ratio = width / height
    candidates = {
        "16:9": 16 / 9,
        "4:3": 4 / 3,
        "1:1": 1,
        "3:4": 3 / 4,
        "9:16": 9 / 16,
        "21:9": 21 / 9,
    }
    return min(candidates, key=lambda item: abs(candidates[item] - ratio))

# 视频prompt
def _video_prompt(creative_plan: CreativePlan) -> str:
    content = creative_plan.content or {}
    prompt = content.get("video_prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt.strip()

    scene_lines: list[str] = []
    scenes = content.get("scenes", [])
    if isinstance(scenes, list):
        for scene in scenes:
            if not isinstance(scene, dict):
                continue
            visual = scene.get("visual", "")
            if isinstance(visual, str) and visual.strip():
                scene_lines.append(visual.strip())

    parts = [
        f"电商短视频，脚本标题：{creative_plan.title}",
        f"核心角度：{content.get('angle', '')}",
        f"开头钩子：{content.get('hook', '')}",
        "镜头画面：" + "；".join(scene_lines),
        f"转化引导：{content.get('cta', '')}",
        "商业广告质感，画面干净，产品主体清晰，适合电商信息流投放。",
    ]
    workflow_lines = _workflow_prompt_lines(content)
    if workflow_lines:
        parts.insert(-1, workflow_lines)
    return "\n".join(part for part in parts if part.strip())

def _video_workflow(creative_plan: CreativePlan) -> dict[str, Any]:
    """视频工作流，统一主流程中的格式、默认值和异常边界。"""
    content = creative_plan.content or {}
    reference_images = _string_list(content.get("reference_images"))
    return {
        "mode": "image_to_video" if reference_images else "text_to_video",
        "reference_images": reference_images,
        "subtitle_lines": _string_list(content.get("subtitle_lines")),
        "voiceover_text": _string_value(content.get("voiceover_text")),
        "edit_notes": _string_value(content.get("edit_notes")),
    }

def _workflow_prompt_lines(content: dict) -> str:
    """工作流promptlines，统一主流程中的格式、默认值和异常边界。"""
    # 按“输入归一化 → 业务校验 → 状态或持久化”推进，异常不得留下半完成结果。
    lines: list[str] = []
    if _string_list(content.get("reference_images")):
        lines.append("Reference image: keep the product shape, package texture, and hero color consistent.")
    subtitle_lines = _string_list(content.get("subtitle_lines"))
    if subtitle_lines:
        lines.append("Subtitle beats: " + " / ".join(subtitle_lines[:6]))
    voiceover_text = _string_value(content.get("voiceover_text"))
    if voiceover_text:
        lines.append("Voiceover: " + voiceover_text)
    edit_notes = _string_value(content.get("edit_notes"))
    if edit_notes:
        lines.append("Editing notes: " + edit_notes)
    return "\n".join(lines)

def _string_list(value: object) -> list[str]:
    """字符串查询，统一主流程中的格式、默认值和异常边界。"""
    # 按“输入归一化 → 业务校验 → 状态或持久化”推进，异常不得留下半完成结果。
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.splitlines() if item.strip()]
    return []

def _string_value(value: object) -> str:
    """字符串值，统一主流程中的格式、默认值和异常边界。"""
    return value.strip() if isinstance(value, str) else ""

def _sanitize_video_prompt(prompt: str) -> str:
    """清洗视频prompt，统一主流程中的格式、默认值和异常边界。"""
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
