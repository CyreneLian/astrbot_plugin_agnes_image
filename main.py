"""
Agnes AI 图像与视频生成插件主入口

依据 Agnes 官方文档进行了原生适配以实现完全免费、较高质量的定制化生成体验，支持文生图、图生图以及视频生成。
- 指令：生图 / 改图 / 生视频 / Agnes帮助
- 依赖：agnes_api.py 中的纯异步封装
"""

from __future__ import annotations

import asyncio
import base64 as _b64
import tempfile
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple, Optional

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import llm_tool
from astrbot.api.message_components import Image as AstrImage, Video, Plain, BaseMessageComponent
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.api.star import Context, Star, register
from astrbot.core.star.star_tools import StarTools
from astrbot.core import astrbot_config

# 本地模块导入
from .models.config import AgnesPluginConfig
from .core.image_service import ImageService
from .core.video_service import VideoService
from .core.uploader import Uploader, DirectUrlImage
from .agnes_api import (
    AgnesAPIError,
    AgnesRequestConfig,
    AgnesVideoRequestConfig,
    PRESET_ASPECT_RATIOS,
    PRESET_RESOLUTIONS,
    PRESET_QUALITIES,
    VIDEO_30_MODELS,
    _close_agnes_sessions,
    generate_image,
    generate_video_task,
)

# Agnes 支持的图像生成模型（来自 /v1/models 实测，仅保留生图模型）
AGNES_MODELS = [
    "agnes-image-2.1-flash",
    "agnes-image-2.5-flash",
]

# Agnes 视频生成模型列表（顺序与配置面板下拉一致：2.5 系列在前，3.0 Preview 在后）
AGNES_VIDEO_MODELS = [
    "agnes-video-v2.0",
    "agnes-video-2.5-flash",
    "agnes-video-2.5",
    "agnes-video-3.0-preview",
]

# 官方已下线的视频模型 → 保留兼容但拦截调用，提示改用 2.5 系列
# 来源：https://wiki.agnes-ai.com/zh-Hans/docs/agnes-video-v20（标题即「已下线」）
AGNES_VIDEO_MODELS_OFFLINE = {
    "agnes-video-v2.0": "已于 2026-09-25 23:59:59 (UTC+8) 正式下线",
}

# 插件名
_PLUGIN_NAME = "astrbot_plugin_agnes_image"
# 临时图片缓存目录名
_CACHE_SUBDIR = "cache"
# 启动时清理超过 1 小时的临时文件
_CACHE_MAX_AGE_SECONDS = 3600

# 补丁状态
_AGNES_FILE_SERVICE_MAGIC_PATCHED = False

@register(
    "astrbot_plugin_agnes_image",
    "往昔的涟漪",
    "Agnes AI 图像与视频生成插件，依据 Agnes 官方文档进行了原生适配以实现完全免费、较高质量的定制化生成体验，支持文生图、图生图以及视频生成，并内置了大模型原生生图/改图工具和大模型原生视频双子工具。",
    "2.4.1",
    "https://github.com/CyreneLian/astrbot_plugin_agnes_image",
)
class AgnesImagePlugin(Star):
    """Agnes AI 图像生成插件"""
    def __init__(self, context: Context, config: dict[str, Any]):
        super().__init__(context)
        # 兼容分组配置（API 与大模型工具配置 / 生图设置 / 视频设置）：
        # 将各分组内的配置项摊平到顶层，便于各处按原键名读取，同时兼容旧的扁平配置。
        # 注意：必须通过「创建新字典」合并，绝不能修改传入的 config 对象本身，
        # 否则会污染 AstrBot 共享的 AstrBotConfig 实例，导致配置面板渲染出多余的扁平配置项。
        _meta_keys = {"type", "description", "hint", "obvious_hint", "items", "default", "options", "slider"}
        _flattened = {}
        for _group_val in list((config or {}).values()):
            if isinstance(_group_val, dict):
                _items = _group_val.get("items") if isinstance(_group_val.get("items"), dict) else _group_val
                if isinstance(_items, dict):
                    for _k, _v in _items.items():
                        if _k not in _meta_keys:
                            _flattened[_k] = _v
        if _flattened:
            config = {**(config or {}), **_flattened}
        # 1. 配置模型化
        self.plugin_config = AgnesPluginConfig.from_dict(config or {})
        try:
            self.plugin_config.validate()
        except ValueError as e:
            logger.error(f"[agnes] 配置校验失败: {e}")

        # 兼容旧代码直接读取 self.config 字典
        self.config = config or {}
        self._cache_dir: Path | None = None

        # 2. 初始化核心逻辑服务层
        self.image_service = ImageService(self)
        self.video_service = VideoService(self)
        self.uploader = Uploader(self)

    # ===== 生命周期 =====

    def _install_astrbot_file_service_magic(self):
        """让 AstrBot 文件服务 token 在有效期内可重复访问。"""
        global _AGNES_FILE_SERVICE_MAGIC_PATCHED

        if _AGNES_FILE_SERVICE_MAGIC_PATCHED:
            logger.info("[agnes] AstrBot 文件服务可重复访问补丁已安装，跳过重复安装")
            return

        if not self.plugin_config.video_enable_astrbot_file_magic:
            logger.info("[agnes] AstrBot 文件服务可重复访问补丁未启用")
            return

        try:
            from astrbot.core import file_token_service

            if getattr(file_token_service, "_agnes_magic_patched", False):
                _AGNES_FILE_SERVICE_MAGIC_PATCHED = True
                logger.info("[agnes] AstrBot 文件服务可重复访问补丁已存在")
                return

            original_handle_file = file_token_service.handle_file

            async def agnes_repeatable_handle_file(file_token: str) -> str:
                async with file_token_service.lock:
                    await file_token_service._cleanup_expired_tokens()

                    if file_token not in file_token_service.staged_files:
                        raise KeyError(f"无效或过期的文件 token: {file_token}")

                    # compat: AstrBot v4.29.4 stores 3-tuple (path, expire, single_use)
                    _entry = file_token_service.staged_files[file_token]
                    file_path, expire_time = _entry[0], _entry[1]
                    if time.time() > expire_time:
                        file_token_service.staged_files.pop(file_token, None)
                        raise KeyError(f"无效或过期的文件 token: {file_token}")

                    if not os.path.exists(file_path):
                        file_token_service.staged_files.pop(file_token, None)
                        raise FileNotFoundError(f"文件不存在: {file_path}")

                    return file_path

            file_token_service._agnes_original_handle_file = original_handle_file
            file_token_service.handle_file = agnes_repeatable_handle_file
            file_token_service._agnes_magic_patched = True
            _AGNES_FILE_SERVICE_MAGIC_PATCHED = True
            logger.info("[agnes] 已安装 AstrBot 文件服务可重复访问补丁：/api/file token 有效期内不会因首次访问失效")
        except Exception as e:
            logger.error(f"[agnes] 安装 AstrBot 文件服务可重复访问补丁失败: {e}", exc_info=True)

    async def initialize(self):
        """插件加载：准备 cache 目录并清理历史临时文件。"""
        try:
            data_dir = StarTools.get_data_dir(_PLUGIN_NAME)
        except Exception as e:
            logger.error(f"[agnes] 无法解析 plugin_data 目录，回退到 /tmp: {e}")
            data_dir = Path(tempfile.gettempdir())
        self._cache_dir = data_dir / _CACHE_SUBDIR
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(f"[agnes] 创建 cache 目录失败，回退到 /tmp: {e}")
            self._cache_dir = Path(tempfile.gettempdir())
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        
        self._purge_stale_cache()
        logger.info(f"[agnes] cache 目录就绪: {self._cache_dir}")
        self._install_astrbot_file_service_magic()

    async def terminate(self):
        """插件卸载：关闭长连接 session。"""
        try:
            await _close_agnes_sessions()
        except Exception as e:
            logger.debug(f"[agnes] terminate 关闭 session 异常（可忽略）: {e}")

    # ===== 内部工具 =====

    def _purge_stale_cache(self):
        """清理 cache 目录中残留临时文件。"""
        if not self._cache_dir or not self._cache_dir.exists():
            return
        try:
            now = time.time()
            for fp in self._cache_dir.iterdir():
                if not fp.is_file():
                    continue
                try:
                    if now - fp.stat().st_mtime > _CACHE_MAX_AGE_SECONDS:
                        fp.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass

    def _build_config(
        self,
        prompt: str,
        reference_images: list[str] | None = None,
        resolution: str | None = None,
        aspect_ratio: str | None = None,
        quality: str | None = None,
        model: str | None = None,
    ) -> AgnesRequestConfig:
        """根据输入参数构建最终请求配置"""
        final_prompt = prompt
        q = quality or self.plugin_config.default_quality
        if q and q != "auto":
            final_prompt = f"{prompt}, {q} quality"

        return AgnesRequestConfig(
            api_base=self.plugin_config.api_base,
            api_key=self.plugin_config.api_key,
            model=model or self.plugin_config.model,
            prompt=final_prompt,
            resolution=resolution or self.plugin_config.default_resolution,
            aspect_ratio=aspect_ratio or self.plugin_config.default_aspect_ratio,
            reference_images=reference_images or [],
            proxy=self.plugin_config.proxy or None,
            timeout=int(self.plugin_config.request_timeout),
            output_format=self.plugin_config.output_format,
        )

    async def _extract_reference_images(
        self, event: AstrMessageEvent
    ) -> list[str]:
        """提取消息中的参考图并转换为 API 支持的格式（公网链接或 base64）"""
        refs = []
        for comp in self.image_service._get_all_message_components(event):
            if not isinstance(comp, AstrImage):
                continue
            
            comp_url = (getattr(comp, "url", None) or "").strip()
            if self.image_service._is_public_url(comp_url):
                refs.append(comp_url)
                continue

            file_field = (getattr(comp, "file", None) or "").strip()
            if self.image_service._is_public_url(file_field):
                refs.append(file_field)
                continue

            # 本地临时图片转 base64
            try:
                local_path = await comp.convert_to_file_path()
                with open(local_path, "rb") as f:
                    raw = f.read()
                b64_str = _b64.b64encode(raw).decode('utf-8')
                refs.append(b64_str)
            except Exception as e:
                logger.error(f"[agnes] 提取本地参考图失败: {e}", exc_info=True)
                raise Exception(f"提取参考图失败: {e}")
        return refs

    async def _extract_video_reference_images(
        self, event: AstrMessageEvent
    ) -> tuple[list[str], list[str], str | None, list[tuple[int, int] | None]]:
        """图生视频提取参考图"""
        refs = []
        notices = []
        status: str | None = None
        dims_list: list[tuple[int, int] | None] = []
        for comp in self.image_service._get_all_message_components(event):
            if not isinstance(comp, AstrImage):
                continue

            comp_url = (getattr(comp, "url", None) or "").strip()
            if self.image_service._is_public_url(comp_url):
                refs.append(comp_url)
                try:
                    local_path = await comp.convert_to_file_path()
                    dims = await self.image_service._read_image_dimensions(local_path)
                except Exception:
                    dims = await self.image_service._read_image_dimensions(comp_url)
                dims_list.append(dims)
                continue

            file_field = (getattr(comp, "file", None) or "").strip()
            if self.image_service._is_public_url(file_field):
                refs.append(file_field)
                try:
                    local_path = await comp.convert_to_file_path()
                    dims = await self.image_service._read_image_dimensions(local_path)
                except Exception:
                    dims = await self.image_service._read_image_dimensions(file_field)
                dims_list.append(dims)
                continue

            method = self.plugin_config.video_img_handling_method

            if method == "astrbot":
                if file_field or comp_url:
                    try:
                        file_path = await comp.convert_to_file_path()
                        
                        # 核心修复：将临时文件复制到插件的 cache 目录，防止事件结束后被 AstrBot 框架的 event.cleanup 自动删除。
                        import shutil
                        import uuid
                        cache_dir = self._cache_dir or Path(tempfile.gettempdir())
                        safe_file_name = f"agnes_ref_{uuid.uuid4().hex}.png"
                        safe_file_path = cache_dir / safe_file_name
                        shutil.copy2(file_path, safe_file_path)
                        
                        from astrbot.core import file_token_service
                        token = await file_token_service.register_file(str(safe_file_path))

                        base_url = self.plugin_config.video_file_service_base_url.rstrip("/")
                        if not base_url:
                            base_url = astrbot_config.get("callback_api_base", "").strip().rstrip("/")

                        if not base_url:
                            raise Exception("未配置插件的“AstrBot文件服务公网地址”，且 AstrBot 设置的「对外可达的回调接口地址」也为空")

                        public_url = f"{base_url}/api/file/{token}"
                        refs.append(public_url)
                        dims = await self.image_service._read_image_dimensions(str(safe_file_path))
                        dims_list.append(dims)
                        logger.info(f"[agnes] 成功通过 AstrBot 本地文件服务生成公网链接: {public_url}")
                        notices.append("🌸 已通过 AstrBot 文件服务成功生成参考图公网链接！")
                        status = "astrbot"
                        continue
                    except Exception as e:
                        logger.error(f"[agnes] 使用 AstrBot 本地文件服务转换失败: {e}")
                        raise Exception(f"AstrBot 本地文件服务转换失败: {e}")

            elif method == "third_party":
                upload_url = self.plugin_config.third_party_upload_url
                token = self.plugin_config.third_party_token
                if file_field or comp_url:
                    try:
                        file_path = await comp.convert_to_file_path()
                        if not upload_url:
                            raise Exception("未配置第三方图床上传 API 地址")
                        uploaded_url = await self.uploader.upload_to_third_party(file_path, upload_url, token)
                        refs.append(uploaded_url)
                        dims = await self.image_service._read_image_dimensions(file_path)
                        dims_list.append(dims)
                        logger.info(f"[agnes] 本地图片成功上传至第三方图床: {uploaded_url}")
                        notices.append("🌸 本地参考图成功上传至第三方图床！")
                        status = "third_party"
                        continue
                    except Exception as e:
                        logger.warning(f"[agnes] 第三方图床上传失败: {e}，尝试回退到免费公网图床...")
                        try:
                            file_path = await comp.convert_to_file_path()
                            uploaded_url = await self.uploader.upload_to_public_host(file_path)
                            refs.append(uploaded_url)
                            dims = await self.image_service._read_image_dimensions(file_path)
                            dims_list.append(dims)
                            notices.append("🌸 第三方图床上传失败，已成功回退至免费公网图床！")
                            status = "fallback_public"
                            continue
                        except Exception as ex:
                            raise Exception(f"第三方图床上传失败且回退公网图床也失败: {ex}")

            else:
                if file_field or comp_url:
                    try:
                        file_path = await comp.convert_to_file_path()
                        uploaded_url = await self.uploader.upload_to_public_host(file_path)
                        refs.append(uploaded_url)
                        dims = await self.image_service._read_image_dimensions(file_path)
                        dims_list.append(dims)
                        logger.info(f"[agnes] 本地图片成功上传至免费公网图床: {uploaded_url}")
                        notices.append("🌸 本地参考图已成功上传至免费公网图床！")
                        status = "public"
                        continue
                    except Exception as e:
                        raise Exception(f"上传至公网图床失败: {e}")

        return refs, notices, status, dims_list

    async def _send_image_result(
        self,
        event: AstrMessageEvent,
        result: dict[str, Any],
        is_img2img: bool = False,
        is_llm_tool: bool = False,
    ):
        """发送图像结果到消息链"""
        b64 = result.get("b64_json")
        url = result.get("url")
        api_latency = result.get("api_latency", 0.0) or 0.0
        retries = result.get("retries", 0) or 0

        if not b64 and not url:
            yield event.plain_result("❌ Agnes 未返回任何图像。")
            return

        is_aioqhttp = event.get_platform_name() == "aiocqhttp"
        output_format = self.plugin_config.output_format
        auto_threshold_bytes = int(self.plugin_config.auto_threshold) * 1024 * 1024

        tmp_path: str | None = None
        send_info: str | None = None
        raw_size = 0
        send_error: Exception | None = None
        send_latency = 0.0

        async def _download_to_temp(download_url: str, prefix: str = "agnes_") -> tuple[str, int]:
            cache_dir = self._cache_dir or Path(tempfile.gettempdir())
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    download_url,
                    proxy=self.plugin_config.proxy or None,
                    timeout=aiohttp.ClientTimeout(total=int(self.plugin_config.request_timeout)),
                ) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"下载图片失败 (HTTP {resp.status})")
                    raw = await resp.read()
            tmp_obj = tempfile.NamedTemporaryFile(
                prefix=prefix,
                suffix=".png",
                dir=str(cache_dir),
                delete=False,
            )
            try:
                tmp_obj.write(raw)
                tmp_obj.flush()
            finally:
                tmp_obj.close()
            return tmp_obj.name, len(raw)

        async def _send_via_stream(path: str) -> bool:
            nonlocal send_info, send_latency, send_error
            from .napcat_stream import upload_file_stream
            stream_start = time.monotonic()
            uploaded_path = await upload_file_stream(event, path)
            if not uploaded_path:
                return False
            mer_stream = MessageEventResult()
            mer_stream.chain.append(DirectUrlImage(uploaded_path))
            await event.send(mer_stream)
            stream_latency = time.monotonic() - stream_start
            send_latency += stream_latency
            send_info = f"Stream直发 {raw_size/1024:.1f}KB"
            send_error = None
            return True

        try:
            if is_aioqhttp and url:
                try:
                    if output_format == "url":
                        mer = MessageEventResult()
                        mer.chain.append(DirectUrlImage(url))
                        send_start = time.monotonic()
                        await event.send(mer)
                        send_latency += time.monotonic() - send_start
                        send_info = "URL直发"
                    else:
                        dl_start = time.monotonic()
                        tmp_path, raw_size = await _download_to_temp(url, prefix="agnes_stream_")
                        send_latency += time.monotonic() - dl_start
                        
                        if raw_size >= auto_threshold_bytes:
                            ok = await _send_via_stream(tmp_path)
                            if not ok:
                                mer = MessageEventResult().file_image(tmp_path)
                                send_start = time.monotonic()
                                await event.send(mer)
                                send_latency += time.monotonic() - send_start
                                send_info = f"file:// {raw_size/1024:.1f}KB"
                        else:
                            with open(tmp_path, "rb") as f:
                                raw_bytes = f.read()
                            b64_str = _b64.b64encode(raw_bytes).decode('utf-8')
                            mer = MessageEventResult().base64_image(b64_str)
                            send_start = time.monotonic()
                            await event.send(mer)
                            send_latency += time.monotonic() - send_start
                            send_info = f"base64 {raw_size/1024:.1f}KB"
                except Exception as e:
                    send_error = e
                    logger.warning(f"[agnes] QQ 图片发送失败: {type(e).__name__}: {e}", exc_info=True)

            else:
                if output_format == "url" and url:
                    mer = MessageEventResult()
                    mer.chain.append(AstrImage.fromURL(url))
                    send_start = time.monotonic()
                    await event.send(mer)
                    send_latency += time.monotonic() - send_start
                    send_info = "URL直发"
                else:
                    if b64:
                        b64_data = b64
                        if b64.startswith("data:"):
                            b64_data = b64.split(",", 1)[1]
                        raw_bytes = _b64.b64decode(b64_data)
                    else:
                        async with aiohttp.ClientSession() as session:
                            async with session.get(
                                url,
                                proxy=self.plugin_config.proxy or None,
                                timeout=aiohttp.ClientTimeout(total=int(self.plugin_config.request_timeout)),
                            ) as resp:
                                if resp.status != 200:
                                    yield event.plain_result(f"❌ 下载图片失败 (HTTP {resp.status})")
                                    return
                                raw_bytes = await resp.read()
                    raw_size = len(raw_bytes)
                    if raw_size < auto_threshold_bytes:
                        b64_str = _b64.b64encode(raw_bytes).decode("utf-8")
                        mer = MessageEventResult().base64_image(b64_str)
                        send_info = f"base64 {raw_size/1024:.1f}KB"
                    else:
                        cache_dir = self._cache_dir or Path(tempfile.gettempdir())
                        tmp_obj = tempfile.NamedTemporaryFile(
                            prefix="agnes_",
                            suffix=".png",
                            dir=str(cache_dir),
                            delete=False,
                        )
                        try:
                            tmp_obj.write(raw_bytes)
                            tmp_obj.flush()
                        finally:
                            tmp_obj.close()
                        tmp_path = tmp_obj.name
                        mer = MessageEventResult().file_image(tmp_path)
                        send_info = f"file:// {raw_size/1024:.1f}KB"
                    send_start = time.monotonic()
                    await event.send(mer)
                    send_latency += time.monotonic() - send_start

        except asyncio.CancelledError:
            raise
        except Exception as e:
            send_error = e
            logger.error(f"[agnes] 图片发送阶段异常: {type(e).__name__}: {e}", exc_info=True)
        finally:
            if tmp_path:
                try:
                    Path(tmp_path).unlink(missing_ok=True)
                except OSError as e:
                    logger.debug(f"[agnes] 清理临时文件失败（可忽略）: {e}")

        if send_error is not None:
            err_type = type(send_error).__name__
            err_text = str(send_error)
            if "Timeout" in err_type:
                msg = (
                    f"❌ 图片发送超时，但已生成成功。\n"
                    f"🖼️ 图片链接: {url}"
                )
            else:
                msg = (
                    f"❌ 图片发送失败: {err_type}: {err_text}\n"
                    f"🖼️ 图片已生成成功，链接: {url}"
                )
            yield event.plain_result(msg)
            return

        # 只有在非 LLM 工具（即指令触发）时才发送统计行
        if not is_llm_tool:
            line_parts = [
                f"⏱ API响应 {api_latency:.1f}s",
                f"发送 {send_latency:.1f}s",
                f"重试 {retries}次",
            ]
            if send_info:
                line_parts.append(send_info)

            await event.send(MessageEventResult().message(" | ".join(line_parts)))

    def _format_error_message(
        self,
        exc: BaseException,
        api_latency: float = 0.0,
        retries: int = 0,
        send_latency: float = 0.0,
    ) -> str:
        lines: list[str] = []

        if isinstance(exc, AgnesAPIError):
            status = exc.status
            title_map = {
                400: "❌ 请求参数错误（HTTP 400）",
                401: "❌ API Key 无效或已过期（HTTP 401）",
                403: "❌ 没有访问权限（HTTP 403）",
                404: "❌ 接口地址不存在（HTTP 404）",
                413: "❌ 请求内容过大（HTTP 413）",
                422: "❌ 请求参数语义错误（HTTP 422）",
                429: "❌ 请求过快或配额已用完（HTTP 429）",
            }
            if status in title_map:
                lines.append(title_map[status])
            elif status and 500 <= status < 600:
                lines.append(f"❌ Agnes 服务端错误（HTTP {status}）")
            elif status:
                lines.append(f"❌ 请求失败（HTTP {status}）")
            else:
                lines.append("❌ Agnes 调用失败")

            if exc.error_code:
                lines.append(f"📄 错误码：`{exc.error_code}`")

            if exc.error_message:
                lines.append(f"💬 错误信息：{exc.error_message}")

            if exc.body and not exc.error_message:
                preview = exc.body[:200]
                if len(exc.body) > 200:
                    preview += "…"
                lines.append(f"📦 响应预览：{preview}")

            # 根据 HTTP 状态码 / 错误码 / 响应内容，附加简短的解决办法提示
            tip = None
            tips_by_status = {
                400: "💡 提示：请求参数有误，可检查参考图 URL 是否公网可访问、参数是否符合官方文档",
                401: "💡 提示：API Key 无效或已过期，请到插件设置中更新 API Key",
                403: "💡 提示：没有访问权限，请检查账号权限或额度",
                404: "💡 提示：接口地址不存在，请检查 api_base 配置是否正确",
                413: "💡 提示：请求内容过大，可压缩图片或降低分辨率",
                422: "💡 提示：请求参数语义有误，请检查参数是否符合官方文档",
                429: "💡 提示：请求过快或配额已用完，请稍后重试",
            }
            if status and 500 <= status < 600:
                tip = "💡 提示：Agnes 服务端暂时不可用（可能维护或过载），请稍后重试"
            else:
                tip = tips_by_status.get(status or 0)
            if exc.error_code:
                tips_by_error_code = {
                    "video_queue_full": "💡 提示：Agnes 视频队列繁忙，请稍后重试",
                    "video_queue_unavailable": "💡 提示：Agnes 视频上传服务暂不可用，请稍后重试",
                    "invalid_request": "💡 提示：请求无效，请检查参数（尤其是参考图 URL 需公网可访问）",
                }
                tip = tips_by_error_code.get(exc.error_code, tip)
            if exc.body:
                body_lower = exc.body.lower()
                if "could not be downloaded" in body_lower or "valid supported image" in body_lower:
                    tip = "💡 提示：参考图 URL 需公网可访问（Agnes 云端有时可能对非常用端口如 6185 无法访问），可改用公网图床或将文件服务反代到 80/443 端口"
                elif "video_queue_full" in body_lower or "video_queue_unavailable" in body_lower or "queue is full" in body_lower:
                    tip = "💡 提示：Agnes 视频队列繁忙或上传服务暂不可用，请稍后重试"
                elif "model" in body_lower and ("not found" in body_lower or "不存在" in body_lower):
                    tip = "💡 提示：模型名称可能有误，请检查插件配置中的模型设置"
            if tip:
                lines.append(tip)
        else:
            lines.append("❌ Agnes 调用失败")
            err_type = type(exc).__name__
            err_str = str(exc)
            if len(err_str) > 200:
                err_str = err_str[:200] + "…"
            lines.append(f"💬 [{err_type}] {err_str}")

            if "Timeout" in err_type:
                lines.append("💡 提示：请求超时，可稍后重试，或检查网络/api_base")
            elif "Connection" in err_type or "Connector" in err_type:
                lines.append("💡 提示：无法连接服务器，请检查 api_base 配置或网络")
            elif "SSL" in err_type or "SSL" in err_str:
                lines.append("💡 提示：SSL/TLS 握手失败，可尝试更换 api_base")

        lines.append(
            f"⏱ API响应 {api_latency:.1f}s | 发送 {send_latency:.1f}s"
        )

        return "\n".join(lines)

    def _validate_inline_opts(self, opts: dict[str, str]) -> str | None:
        errors: list[str] = []
        if "res" in opts and opts["res"] not in PRESET_RESOLUTIONS:
            errors.append(f"◆ --res 仅支持 {'/'.join(PRESET_RESOLUTIONS)}，当前值：{opts['res']}")
        if "ratio" in opts and opts["ratio"] not in PRESET_ASPECT_RATIOS:
            errors.append(f"◆ --ratio 仅支持 {'/'.join(PRESET_ASPECT_RATIOS)}，当前值：{opts['ratio']}")
        if "quality" in opts and opts["quality"] not in PRESET_QUALITIES:
            errors.append(f"◆ --quality 仅支持 {'/'.join(PRESET_QUALITIES)}，当前值：{opts['quality']}")
        if "model" in opts and opts["model"] not in AGNES_MODELS:
            errors.append(f"◆ --model 仅支持 {'/'.join(AGNES_MODELS)}，当前值：{opts['model']}")

        selected_model = opts.get("model") or self.plugin_config.model
        selected_res = opts.get("res") or self.plugin_config.default_resolution
        selected_ratio = opts.get("ratio") or self.plugin_config.default_aspect_ratio
        if selected_model == "agnes-image-2.5-flash" and selected_ratio in ("4:5", "5:4"):
            errors.append("◆ `agnes-image-2.5-flash` 不支持 4:5 / 5:4 长宽比，请改用 `--ratio 1:1/16:9/3:2` 等。")

        if not errors:
            return None
        if len(errors) == 1:
            return f"❌ {errors[0][1:]}"
        return "❌ 参数错误（{}项）：\n{}".format(len(errors), "\n".join(errors))

    # ===== 指令 =====

    @llm_tool(name="agnes_generate_image")
    async def agnes_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str,
        model: str = "",
        aspect_ratio: str = "",
        resolution: str = ""
    ) -> str:
        """
        当用户表示想生图、画图、绘图、改图或生成图片时调用此工具。根据用户提供的自然语言描述生成一张艺术图片。

        支持的图像模型及其参数：
        - agnes-image-2.1-flash：分辨率 1K/2K/4K；比例 1:1/16:9/4:3/3:2/9:16/4:5/5:4/21:9/3:4/2:3。
        - agnes-image-2.5-flash：分辨率 1K/2K/4K（4K 仅支持 1:1）；比例 1:1/16:9/4:3/3:2/9:16/2:3/3:4/21:9。

        注意：所有参数需与所选模型匹配（具体支持范围见上方模型说明）；如果用户没有明确要求某个参数，请留空该参数，使用插件默认值。

        Args:
            prompt (str): 图片生成的详细提示词描述（建议使用较详细英文描述或中文描述）。
            model (str, optional): 图像模型，可选 agnes-image-2.1-flash / agnes-image-2.5-flash。
            aspect_ratio (str, optional): 图片长宽比。
            resolution (str, optional): 分辨率档位。
        """

        if not self.plugin_config.enable_llm_tools:
            return "❌ 大模型生图/视频工具已被管理员在插件设置中关闭（API 与大模型工具配置 -> 启用大模型原生工具）。"
        if not prompt.strip():
            return "error:请提供要画的图像描述提示词。"

        if not self.plugin_config.api_key:
            return "error:Bot 尚未在 Agnes 插件设置中配置 api_key。"

        opts = self.image_service._parse_options(prompt)
        clean_prompt = opts.pop("prompt", prompt.strip())

        # 支持大模型选择模型（白名单校验），为空时使用插件配置的默认模型
        model_to_use = (model.strip() or opts.get("model") or self.plugin_config.model).strip()
        if model_to_use not in AGNES_MODELS:
            return f"error:模型不受支持: {model_to_use}。支持的模型: {' / '.join(AGNES_MODELS)}"

        ratio_to_use = aspect_ratio.strip() or opts.get("ratio")
        res_to_use = resolution.strip() or opts.get("res")

        val_opts = {"model": model_to_use}
        if ratio_to_use:
            val_opts["ratio"] = ratio_to_use
        if res_to_use:
            val_opts["res"] = res_to_use

        err = self._validate_inline_opts(val_opts)
        if err:
            return f"error:{err}"

        try:
            ref_images = await self._extract_reference_images(event)
        except Exception as e:
            logger.error(f"[agnes] LLM 生图提取参考图失败: {e}", exc_info=True)
            ref_images = []

        try:
            cfg = self._build_config(
                prompt=clean_prompt,
                reference_images=ref_images,
                resolution=res_to_use,
                aspect_ratio=ratio_to_use,
                quality=opts.get("quality"),
                model=model_to_use,
            )
        except Exception as e:
            logger.error(f"[agnes] LLM 生图配置构建失败: {e}", exc_info=True)
            return f"error:配置构建错误 - {e}"

        t0 = time.monotonic()
        try:
            result = await generate_image(cfg)
        except Exception as e:
            logger.error(f"[agnes] LLM 生图 Agnes generate failed: {e}", exc_info=True)
            api_latency = getattr(e, "api_latency", 0.0) or 0.0
            return self._format_error_message(
                e,
                api_latency=api_latency,
                retries=getattr(e, "retries", 0) or 0,
                send_latency=time.monotonic() - t0 - api_latency,
            )

        is_img2img = bool(ref_images)
        try:
            async for out in self._send_image_result(event, result, is_img2img=is_img2img, is_llm_tool=True):
                pass
            return f"绘画魔法施展成功！已成功为您生成并发送图片（描述: {clean_prompt}）。"
        except Exception as e:
            logger.error(f"[agnes] LLM 生图发送结果阶段异常: {e}", exc_info=True)
            return f"生成图片成功，但在发送阶段失败: {e}"

    @filter.command("生图")
    async def cmd_generate(self, event: AstrMessageEvent, prompt: str):
        """文生图指令"""
        t0 = time.monotonic()
        try:
            raw = self.image_service._extract_prompt(event, prompt, ("生图",))
            opts = self.image_service._parse_options(raw)
            clean_prompt = opts.pop("prompt", "")
            if not clean_prompt:
                yield event.plain_result(
                    "❌ 请提供生图描述，例如：\n"
                    "生图 一只坐在月亮上的猫\n"
                    "生图 一只猫 --res 2K --ratio 16:9"
                )
                return

            if not self.plugin_config.api_key:
                yield event.plain_result("❌ 尚未配置 api_key，请先在插件配置中填写 Agnes AI 密钥。")
                return

            inline_keep = bool(opts.pop("keep_size", False))
            config_keep = self.plugin_config.keep_original_size
            keep_size = inline_keep or config_keep

            err = self._validate_inline_opts(opts)
            if err:
                yield event.plain_result(err)
                return

            try:
                ref_images = await self._extract_reference_images(event)
            except Exception as e:
                logger.error(f"[agnes] 生图提取参考图失败: {e}", exc_info=True)
                yield event.plain_result(f"❌ 生图提取参考图失败: {type(e).__name__}: {e}")
                return

            keep_aspect_ratio: str | None = None
            if ref_images:
                yield event.plain_result("🔍 检测到参考图，自动切换为图生图模式...\n🎨 正在调用 Agnes 进行图生图...")
                
                if keep_size:
                    first_image = None
                    for comp in self.image_service._get_all_message_components(event):
                        if isinstance(comp, AstrImage):
                            first_image = comp
                            break
                    if first_image:
                        try:
                            local_path = await first_image.convert_to_file_path()
                            dim = await self.image_service._read_image_dimensions(local_path)
                        except Exception as e:
                            logger.warning(f"[agnes] 生图转换本地路径读取尺寸失败: {e}")
                            comp_url = getattr(first_image, "url", "") or getattr(first_image, "file", "")
                            dim = await self.image_service._read_image_dimensions(comp_url)
                        
                        if dim:
                            w0, h0 = dim
                            aspect = self.image_service._compute_aspect_ratio(w0, h0)
                            if aspect:
                                keep_aspect_ratio = aspect
                                source = "命令行" if inline_keep else "插件配置（keep_original_size）"
                                logger.info(f"[agnes] 生图保留比例已启用（{source}），原图 {w0}x{h0} → 比例 {aspect}（档位走配置）")
                            else:
                                yield event.plain_result("⚠️ 保留比例启用失败：无法解析参考图比例，将按 --ratio 生成。")
                        else:
                            err_detail = "未知原因"
                            try:
                                from PIL import Image
                                import urllib.request
                                test_target = local_path if 'local_path' in locals() else (getattr(first_image, "url", "") or getattr(first_image, "file", ""))
                                if test_target.startswith("file://"):
                                    path_str = urllib.request.url2pathname(test_target[len("file://"):])
                                    if os.name == 'nt' and path_str.startswith('/') and path_str[2] == ':':
                                        path_str = path_str[1:]
                                    p_obj = Path(path_str)
                                    if not p_obj.exists():
                                        err_detail = f"文件不存在: {path_str}"
                                    else:
                                        Image.open(p_obj)
                                elif test_target.startswith(("http://", "https://")):
                                    err_detail = f"网络链接无法在本地直接读取: {test_target}"
                                else:
                                    p_obj = Path(test_target)
                                    if not p_obj.exists():
                                        err_detail = f"本地文件不存在: {test_target}"
                                    else:
                                        Image.open(p_obj)
                            except Exception as ex:
                                err_detail = f"{type(ex).__name__}: {ex}"
                            
                            yield event.plain_result(
                                f"⚠️ 保留比例启用失败：无法读取参考图尺寸。\n"
                                f"🔍 输入参数: {test_target if 'test_target' in locals() else '无'}\n"
                                f"❌ 错误详情: {err_detail}\n"
                                f"将按 --ratio 生成。"
                            )
            else:
                yield event.plain_result("🎨 正在调用 Agnes 生成图像...")

            try:
                cfg = self._build_config(
                    prompt=clean_prompt,
                    reference_images=ref_images,
                    resolution=opts.get("res"),
                    aspect_ratio=keep_aspect_ratio or opts.get("ratio"),
                    quality=opts.get("quality"),
                    model=opts.get("model"),
                )
            except Exception as e:
                logger.error(f"[agnes] 生图配置构建失败: {e}", exc_info=True)
                yield event.plain_result(f"❌ 生图配置构建失败: {type(e).__name__}: {e}")
                return

            try:
                result = await generate_image(cfg)
            except Exception as e:
                logger.error(f"Agnes generate failed: {e}", exc_info=True)
                api_latency = getattr(e, "api_latency", 0.0) or 0.0
                yield event.plain_result(
                    self._format_error_message(
                        e,
                        api_latency=api_latency,
                        retries=getattr(e, "retries", 0) or 0,
                        send_latency=time.monotonic() - t0 - api_latency,
                    )
                )
                return

            is_img2img = bool(ref_images)
            try:
                async for out in self._send_image_result(event, result, is_img2img=is_img2img):
                    yield out
            except Exception as e:
                logger.error(f"[agnes] 生图发送结果阶段异常: {e}", exc_info=True)
                yield event.plain_result(f"❌ 生图发送结果阶段异常: {type(e).__name__}: {e}")
                return

        except Exception as e:
            logger.error(f"[agnes] cmd_generate 未捕获异常: {e}", exc_info=True)
            yield event.plain_result(f"❌ 生图指令异常: {type(e).__name__}: {e}")
            return

    @llm_tool(name="agnes_submit_video")
    async def agnes_submit_video(
        self,
        event: AstrMessageEvent,
        prompt: str,
        model: str = "",
        resolution: str = "",
        aspect_ratio: str = "",
        duration: str = ""
    ) -> str:
        """
        当用户表示想生成视频、生视频、拍视频、制作视频或想让图片动起来时调用此工具。
        该工具仅负责提交任务并返回 task_id。
        大模型在成功获得 task_id 后，必须立即向用户回复一条自然语言消息（告知任务已成功提交，并提醒用户过几分钟后再让大模型进行进度查询）。

        支持的视频模型及其参数：
        - agnes-video-3.0-preview：仅文生视频（不支持参考图）；分辨率 1080P；比例 16:9/9:16/1:1/4:3/3:4/21:9；时长 5s/10s/12s/15s。
        - agnes-video-2.5-flash：支持文生视频与图生视频；分辨率 720P；比例 16:9/9:16/1:1/4:3/3:4/21:9；时长 5s/10s/12s。
        - agnes-video-2.5：支持文生视频与图生视频；分辨率 720P/1080P/2K；比例 16:9/9:16/1:1/4:3/3:4/21:9；时长 5s/10s/12s。

        注意：所有参数需与所选模型匹配（具体支持范围见上方模型说明）；如果用户没有明确要求某个参数，请留空该参数，使用插件默认值。

        Args:
            prompt (str): 视频生成的详细描述（建议使用较详细英文描述或中文描述）。
            model (str, optional): 视频模型，可选 agnes-video-3.0-preview / agnes-video-2.5-flash / agnes-video-2.5（注意：agnes-video-3.0-preview 与 agnes-video-2.5 均为付费模型，如无用户明确要求请勿主动使用）。
            resolution (str, optional): 视频分辨率档位。
            aspect_ratio (str, optional): 视频长宽比。
            duration (str, optional): 视频时长。
        """

        if not self.plugin_config.enable_llm_tools:
            return "❌ 大模型生图/视频工具已被管理员在插件设置中关闭（API 与大模型工具配置 -> 启用大模型原生工具）。"
        if not prompt.strip():
            return "error:请提供要生成的视频描述。"

        if not self.plugin_config.api_key:
            return "error:Bot 尚未在 Agnes 插件设置中配置 api_key。"

        opts = self.image_service._parse_options(prompt)
        clean_prompt = opts.pop("prompt", prompt.strip())

        ref_images = []
        is_img2img = False
        for comp in self.image_service._get_all_message_components(event):
            if isinstance(comp, AstrImage):
                is_img2img = True
                break

        # 3.0 Preview 仅支持文生视频：携带参考图时前置拦截，避免白白上传参考图后被云端拒绝
        _pending_model = (model.strip() or opts.get("model") or self.plugin_config.video_model).strip()
        if is_img2img and _pending_model in VIDEO_30_MODELS:
            return (
                f"error:{_pending_model} 仅支持文生视频，不支持参考图（图生视频 / 关键帧）。"
                f"如需图生视频请改用 agnes-video-2.5-flash（免费）或 agnes-video-2.5。"
            )

        if is_img2img:
            try:
                ref_images, _, _, _ = await self._extract_video_reference_images(event)
            except Exception as e:
                logger.error(f"[agnes] LLM 生视频提取参考图失败: {e}", exc_info=True)
                return f"error:生成视频失败：参考图转换失败 {e}"

        # 支持大模型选择模型（白名单校验），为空时使用插件配置的默认模型
        video_model = (model.strip() or opts.get("model") or self.plugin_config.video_model).strip()
        if video_model not in AGNES_VIDEO_MODELS:
            _alive_models = [m for m in AGNES_VIDEO_MODELS if m not in AGNES_VIDEO_MODELS_OFFLINE]
            return f"error:模型不受支持: {video_model}。支持的模型: {' / '.join(_alive_models)}"
        _offline = AGNES_VIDEO_MODELS_OFFLINE.get(video_model)
        if _offline:
            return f"error:模型 {video_model} 已下线（{_offline}），请改用 {' / '.join(m for m in AGNES_VIDEO_MODELS if m not in AGNES_VIDEO_MODELS_OFFLINE)}"

        res = resolution.strip() or self.plugin_config.video_default_resolution
        ratio = aspect_ratio.strip() or self.plugin_config.video_default_aspect_ratio
        duration_val = duration.strip() or self.plugin_config.video_default_duration

        # 3.0 Preview 固定 1080P：大模型未显式传分辨率时按模型自动对齐
        if video_model in VIDEO_30_MODELS and not resolution.strip():
            res = "1080P"

        # 严格按所选模型校验，非法参数全部收集后组合返回错误（不再静默回退默认值）
        _caps = self._video_model_caps(video_model)
        _errors: list[str] = []
        # 归一化：分辨率统一大写（720p -> 720P），时长统一小写（10S -> 10s），大小写不敏感
        res_norm = str(res).strip().upper()
        dur_norm = str(duration_val).strip().lower()
        allowed_res = {str(r).strip().upper() for r in _caps["res"]}
        allowed_durs = {str(d).strip().lower() for d in _caps["durations"]}
        if res_norm not in allowed_res:
            _errors.append(
                f"◆ 分辨率档位不受 {video_model} 支持: {res}。"
                f"支持: {_caps['res_label']}"
            )
        if ratio not in set(_caps["ratio"]):
            _errors.append(
                f"◆ 长宽比不受 {video_model} 支持: {ratio}。"
                f"支持: {self._fmt_ratio_list(_caps['ratio'])}"
            )
        # 时长校验：按模型能力表（2.5 系列支持 12s，旧版模型支持更长档位）
        if dur_norm not in allowed_durs:
            _errors.append(
                f"◆ 视频时长不受 {video_model} 支持: {duration_val}。"
                f"支持的时长: {_caps['durations_label']}"
            )
        if _errors:
            if len(_errors) == 1:
                return f"error:{_errors[0][1:]}"
            return "error:参数错误（{}项）：\n{}".format(len(_errors), "\n".join(_errors))

        cfg = AgnesVideoRequestConfig(
            api_base=self.plugin_config.api_base,
            api_key=self.plugin_config.api_key,
            model=video_model,
            prompt=clean_prompt,
            reference_images=ref_images,
            duration=duration_val,
            proxy=self.plugin_config.proxy or None,
            timeout=int(self.plugin_config.video_request_timeout),
            output_format=self.plugin_config.video_output_format,
            resolution=res,
            aspect_ratio=ratio,
        )

        try:
            from .agnes_api import _build_video_payload, _get_agnes_session, _parse_error_body
            payload = _build_video_payload(cfg)
            headers = {
                "Authorization": f"Bearer {cfg.api_key}",
                "Content-Type": "application/json"
            }
            url = f"{cfg.api_base.rstrip('/')}/videos"
            session = await _get_agnes_session(cfg.proxy)
            async with session.post(url, json=payload, headers=headers) as resp:
                body = await resp.text()
                if resp.status != 200:
                    err_code, err_msg = _parse_error_body(body)
                    detail = " / ".join(x for x in (err_code, err_msg) if x) or "未知错误"
                    return f"error:提交视频任务失败 (HTTP {resp.status}) - {detail}"
                import json
                data = json.loads(body)
                # 官方查询接口以 video_id 为准：3.0 Preview 文档明确 id / task_id 不能替代 video_id
                # 传入查询参数，故优先返回 video_id，取不到时再回退 id / task_id。
                task_id = data.get("video_id") or data.get("id") or data.get("task_id")
                if not task_id:
                    return f"error:提交视频任务失败，未获取到 task_id: {data}"
                return f"success:task_id={task_id}"
        except Exception as e:
            logger.error(f"[agnes] LLM 提交视频任务异常: {e}", exc_info=True)
            return f"error:提交视频任务异常：{e}"

    @llm_tool(name="agnes_check_video")
    async def agnes_check_video(
        self,
        event: AstrMessageEvent,
        task_id: str
    ) -> str:
        """
        根据 task_id 轮询检查视频生成进度。
        如果视频已生成完成，该工具会自动向用户发送视频，并返回 success 状态。
        大模型必须在看到 success 状态后，回复用户"视频生成成功"。

        Args:
            task_id (str): 之前由 agnes_submit_video 返回的任务 ID。
        """

        if not self.plugin_config.enable_llm_tools:
            return "❌ 大模型生图/视频工具已被管理员在插件设置中关闭（API 与大模型工具配置 -> 启用大模型原生工具）。"
        if not task_id.strip():
            return "error:缺少 task_id"

        try:
            from .agnes_api import _get_agnes_session, _parse_error_body, _pick_video_url
            import asyncio, time, json
            
            headers = {"Authorization": f"Bearer {self.plugin_config.api_key}"}
            session = await _get_agnes_session(self.plugin_config.proxy)
            
            # 轮询：官方推荐 GET /agnesapi?video_id=<VIDEO_ID>&model_name=<MODEL>
            # 适用于 text / keyframe / reference 全部模式；旧端点 /videos/{task_id} 作为兜底
            from urllib.parse import quote
            _api_root = self.plugin_config.api_base.rstrip("/")
            if _api_root.endswith("/v1"):
                _api_root = _api_root[:-3]
            _model_name = getattr(self.plugin_config, "video_model", "") or "agnes-video-2.5-flash"
            poll_urls = [
                f"{_api_root}/agnesapi?video_id={quote(task_id, safe='')}&model_name={quote(_model_name, safe='')}",
                f"{self.plugin_config.api_base.rstrip('/')}/videos/{task_id}",
            ]
            
            t0 = time.monotonic()
            poll_idx = 0
            while time.monotonic() - t0 < int(self.plugin_config.video_request_timeout):
                poll_url = poll_urls[min(poll_idx, len(poll_urls) - 1)]
                async with session.get(poll_url, headers=headers) as resp:
                    if resp.status == 404 and poll_idx < len(poll_urls) - 1:
                        # 官方端点查不到，切换到兜底端点重试
                        poll_idx += 1
                        continue
                    if resp.status != 200:
                        body = await resp.text()
                        err_code, err_msg = _parse_error_body(body)
                        detail = " / ".join(x for x in (err_code, err_msg) if x) or "未知错误"
                        return f"error:轮询视频任务失败 (HTTP {resp.status}) - {detail}"
                    
                    data = await resp.json()
                    status = data.get("status")
                    # 容错：只要能解析出合法视频地址就视为成功（与指令路径一致）。
                    # 官方端点返回顶层 url，/videos 端点返回 metadata.url，两条都覆盖；
                    # 部分平台生成完毕后可能因回调/转码报错把状态写成 failed，但视频已生成。
                    video_url = _pick_video_url(data)
                    if video_url:
                        mer = MessageEventResult()
                        mer.chain.append(Video.fromURL(video_url))
                        await event.send(mer)
                        return f"success:视频生成成功！视频链接：{video_url}"
                    if status in ["completed", "succeeded"]:
                        return "error:视频已完成但未找到 URL"
                    elif status in ["failed", "error", "cancelled", "canceled"]:
                        err_msg = (
                            data.get("error", {}).get("message")
                            if isinstance(data.get("error"), dict)
                            else data.get("error")
                        ) or data.get("message") or data.get("detail") or "未知错误"
                        return f"error:视频生成失败：{err_msg}"
                    elif status in ["queued", "pending", "processing", "starting", "running", "in_progress"]:
                        await asyncio.sleep(5)
                    else:
                        return f"error:未知状态：{status}"
            return "error:视频生成超时"
        except Exception as e:
            logger.error(f"[agnes] LLM 轮询视频异常: {e}", exc_info=True)
            return f"error:轮询视频异常：{e}"

    @filter.command("改图")
    async def cmd_modify(self, event: AstrMessageEvent, prompt: str):
        """图生图指令"""
        raw = self.image_service._extract_prompt(event, prompt, ("改图",))
        opts = self.image_service._parse_options(raw)
        clean_prompt = opts.pop("prompt", "")
        if not clean_prompt:
            yield event.plain_result(
                "❌ 请提供改图描述，例如：\n改图 把它变成赛博朋克风格 --ratio 16:9"
            )
            return

        if not self.plugin_config.api_key:
            yield event.plain_result("❌ 尚未配置 api_key，请先在插件配置中填写 Agnes AI 密钥。")
            return

        ref_images = await self._extract_reference_images(event)
        if not ref_images:
            yield event.plain_result("❌ 改图模式需要参考图，请把图片和「改图 描述」一起发出来。")
            return

        inline_keep = bool(opts.pop("keep_size", False))
        config_keep = self.plugin_config.keep_original_size
        keep_size = inline_keep or config_keep

        err = self._validate_inline_opts(opts)
        if err:
            yield event.plain_result(err)
            return

        keep_aspect_ratio: str | None = None
        if keep_size:
            first_image = None
            for comp in self.image_service._get_all_message_components(event):
                if isinstance(comp, AstrImage):
                    first_image = comp
                    break
            if first_image:
                try:
                    local_path = await first_image.convert_to_file_path()
                    dim = await self.image_service._read_image_dimensions(local_path)
                except Exception as e:
                    logger.warning(f"[agnes] 改图转换本地路径读取尺寸失败: {e}")
                    comp_url = getattr(first_image, "url", "") or getattr(first_image, "file", "")
                    dim = await self.image_service._read_image_dimensions(comp_url)
                
                if dim:
                    w0, h0 = dim
                    aspect = self.image_service._compute_aspect_ratio(w0, h0)
                    if aspect:
                        keep_aspect_ratio = aspect
                        source = "命令行" if inline_keep else "插件配置（keep_original_size）"
                        logger.info(f"[agnes] 改图保留比例已启用（{source}），原图 {w0}x{h0} → 比例 {aspect}（分辨率仍按设置）")
                    else:
                        yield event.plain_result("⚠️ 保留比例启用失败：无法解析参考图比例，将按 --ratio 生成。")
                else:
                    err_detail = "未知原因"
                    try:
                        from PIL import Image
                        import urllib.request
                        test_target = local_path if 'local_path' in locals() else (getattr(first_image, "url", "") or getattr(first_image, "file", ""))
                        if test_target.startswith("file://"):
                            path_str = urllib.request.url2pathname(test_target[len("file://"):])
                            if os.name == 'nt' and path_str.startswith('/') and path_str[2] == ':':
                                path_str = path_str[1:]
                            p_obj = Path(path_str)
                            if not p_obj.exists():
                                err_detail = f"文件不存在: {path_str}"
                            else:
                                Image.open(p_obj)
                        elif test_target.startswith(("http://", "https://")):
                            err_detail = f"网络链接无法在本地直接读取: {test_target}"
                        else:
                            p_obj = Path(test_target)
                            if not p_obj.exists():
                                err_detail = f"本地文件不存在: {test_target}"
                            else:
                                Image.open(p_obj)
                    except Exception as ex:
                        err_detail = f"{type(ex).__name__}: {ex}"
                    
                    yield event.plain_result(
                        f"⚠️ 保留比例启用失败：无法读取参考图尺寸。\n"
                        f"🔍 输入参数: {test_target if 'test_target' in locals() else '无'}\n"
                        f"❌ 错误详情: {err_detail}\n"
                        f"将按 --ratio 生成。"
                    )
            else:
                yield event.plain_result(
                    "⚠️ 保留比例启用失败：未找到参考图，将按 --ratio 生成"
                )

        yield event.plain_result("🎨 正在调用 Agnes 进行图生图...")

        cfg = self._build_config(
            prompt=clean_prompt,
            reference_images=ref_images,
            resolution=opts.get("res"),
            aspect_ratio=keep_aspect_ratio or opts.get("ratio"),
            quality=opts.get("quality"),
            model=opts.get("model"),
        )
        t0 = time.monotonic()
        try:
            result = await generate_image(cfg)
        except Exception as e:
            logger.error(f"Agnes img2img failed: {e}", exc_info=True)
            api_latency = getattr(e, "api_latency", 0.0) or 0.0
            yield event.plain_result(
                self._format_error_message(
                    e,
                    api_latency=api_latency,
                    retries=getattr(e, "retries", 0) or 0,
                    send_latency=time.monotonic() - t0 - api_latency,
                )
            )
            return

        async for out in self._send_image_result(event, result, is_img2img=True):
            yield out

    def _video_model_caps(self, model: str) -> dict:
        """按当前模型返回支持的分辨率/比例集合与提示文本"""
        m = (model or "").strip()
        if m == "agnes-video-3.0-preview":
            return {
                "res": ["1080P"],
                "ratio": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"],
                "res_label": "1080P",
                "durations": ["5s", "10s", "12s", "15s"],
                "durations_label": "5s / 10s / 12s / 15s",
            }
        if m == "agnes-video-2.5-flash":
            return {
                "res": ["720P"],
                "ratio": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"],
                "res_label": "720P",
                "durations": ["5s", "10s", "12s"],
                "durations_label": "5s / 10s / 12s",
            }
        if m == "agnes-video-2.5":
            return {
                "res": ["720P", "1080P", "2K"],
                "ratio": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"],
                "res_label": "720P / 1080P / 2K",
                "durations": ["5s", "10s", "12s"],
                "durations_label": "5s / 10s / 12s",
            }
        # 默认：兼容档（面板已不再暴露旧版模型，此档仅作兜底）
        return {
            "res": ["480p", "720p", "1080p"],
            "ratio": ["16:9", "9:16", "1:1", "4:3", "3:4"],
            "res_label": "480p / 720p / 1080p",
            "durations": ["5s", "10s", "12s", "15s", "18s"],
            "durations_label": "5s / 10s / 12s / 15s / 18s",
        }

    @staticmethod
    def _fmt_ratio_list(ratios) -> str:
        return " / ".join(ratios)

    @filter.command("生视频")
    async def cmd_generate_video(self, event: AstrMessageEvent, prompt: str):
        """生视频指令"""
        raw = self.image_service._extract_prompt(event, prompt, ("生视频",))
        opts = self.image_service._parse_options(raw)
        clean_prompt = opts.pop("prompt", "")
        async for out in self._process_video_request(event, clean_prompt, opts):
            yield out

    async def _process_video_request(
        self, event: AstrMessageEvent, prompt: str, opts: dict[str, Any]
    ):
        if not prompt:
            yield event.plain_result("❌ 缺少描述！请提供视频描述。")
            return

        api_key = self.plugin_config.api_key
        if not api_key:
            yield event.plain_result("❌ 未配置 API Key，请在插件设置中填写。")
            return

        video_model = opts.get("model") or self.plugin_config.video_model
        # 生视频指令支持 --model 选择模型（白名单校验）
        if video_model not in AGNES_VIDEO_MODELS:
            yield event.plain_result(
                f"❌ --model 仅支持 {'/'.join(m for m in AGNES_VIDEO_MODELS if m not in AGNES_VIDEO_MODELS_OFFLINE)}，当前值：{video_model}"
            )
            return
        # 已下线模型拦截（官方公告：保留兼容但禁止调用，避免提交后取不到结果）
        _offline = AGNES_VIDEO_MODELS_OFFLINE.get(video_model)
        if _offline:
            _alive = [m for m in AGNES_VIDEO_MODELS if m not in AGNES_VIDEO_MODELS_OFFLINE]
            yield event.plain_result(
                f"❌ 视频模型 {video_model} 已下线（{_offline}）\n"
                f"请改用：{' / '.join(_alive)}"
            )
            return
        # 3.0 Preview 仅支持文生视频：携带参考图时前置拦截，避免提交后被云端 400 拒绝
        if video_model in VIDEO_30_MODELS:
            for comp in self.image_service._get_all_message_components(event):
                if isinstance(comp, AstrImage):
                    yield event.plain_result(
                        f"❌ {video_model} 仅支持文生视频，不支持参考图（图生视频 / 关键帧）。\n"
                        f"如需图生视频请改用 agnes-video-2.5-flash（免费）或 agnes-video-2.5。"
                    )
                    return
        video_duration = opts.get("duration") or self.plugin_config.video_default_duration
        video_output_format = self.plugin_config.video_output_format

        is_img2img = False
        for comp in self.image_service._get_all_message_components(event):
            if isinstance(comp, AstrImage):
                is_img2img = True
                break

        if is_img2img:
            yield event.plain_result("🌸 正在调用Agnes生成视频...\n🎬 检测到参考图，自动切换为图生视频模式...")
            try:
                reference_images, convert_notices, ref_status, ref_dims = await self._extract_video_reference_images(event)
            except Exception as e:
                logger.error(f"[agnes] 生视频提取参考图失败: {e}", exc_info=True)
                await event.send(MessageEventResult().message(f"❌ 参考图转换失败：{e}"))
                return

            second_msg = None
            if ref_status == "astrbot":
                second_msg = "🌸 已通过 AstrBot 文件服务成功生成参考图公网链接！\n⏳ 视频生成任务已提交，预计需要几分钟（时长: {0}），请耐心等待...".format(video_duration)
            elif ref_status == "third_party":
                second_msg = "🌸 已将本地参考图成功上传至第三方图床！\n⏳ 视频生成任务已提交，预计需要几分钟（时长: {0}），请耐心等待...".format(video_duration)
            elif ref_status == "fallback_public":
                second_msg = "🌸 已回退并将本地参考图成功上传至免费公网图床！\n⏳ 视频生成任务已提交，预计需要几分钟（时长: {0}），请耐心等待...".format(video_duration)
            elif ref_status == "public":
                second_msg = "🌸 已将本地参考图成功上传至免费公网图床！\n⏳ 视频生成任务已提交，预计需要几分钟（时长: {0}），请耐心等待...".format(video_duration)
            else:
                second_msg = f"⏳ 视频生成任务已提交，预计需要几分钟（时长: {video_duration}），请耐心等待..."
            await event.send(MessageEventResult().message(second_msg))
        else:
            reference_images, _convert_notices, ref_status, ref_dims = [], [], None, []
            yield event.plain_result("🌸 正在调用Agnes生成视频...\n⏳ 视频生成任务已提交，预计需要几分钟（时长: {0}），请耐心等待...".format(video_duration))

        res = opts.get("res") or self.plugin_config.video_default_resolution
        ratio = opts.get("ratio") or self.plugin_config.video_default_aspect_ratio

        # 3.0 Preview 固定 1080P：用户未显式指定分辨率时按模型自动对齐，
        # 避免配置面板默认值仍是 720P 导致每条指令都必然报参数错误
        if video_model in VIDEO_30_MODELS and not opts.get("res"):
            res = "1080P"
        
        keep_original_size = self.plugin_config.video_keep_original_size
        if opts.get("keep_size") is True:
            keep_original_size = True
            
        if is_img2img and keep_original_size:
            first_dim = None
            if ref_dims:
                for d in ref_dims:
                    if d:
                        first_dim = d
                        break
            if first_dim:
                w0, h0 = first_dim
                aspect = self.image_service._compute_aspect_ratio(w0, h0, ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"])
                if aspect:
                    ratio = aspect
                    logger.info(f"[agnes] 视频保留比例已启用，原图 {w0}x{h0} -> 自动匹配比例: {aspect}（分辨率仍按设置）")
                else:
                    yield event.plain_result(f"⚠️ 视频保留比例失败：无法解析参考图比例 ({w0}x{h0})，将按默认/指令比例生成。")
            else:
                raw_target = "未知"
                if reference_images:
                    raw_target = reference_images[0]
                yield event.plain_result(
                    f"⚠️ 视频保留比例失败：无法读取参考图尺寸。\n"
                    f"🔍 输入参数: {raw_target}\n"
                    f"将按默认/指令比例生成。"
                )
        
        caps = self._video_model_caps(video_model)
        # 归一化：分辨率统一大写（720p -> 720P），时长统一小写（10S -> 10s），大小写不敏感
        res_norm = str(res).strip().upper()
        dur_norm = str(video_duration).strip().lower()
        allowed_res = {str(r).strip().upper() for r in caps["res"]}
        allowed_ratio = set(caps["ratio"])
        allowed_durs = {str(d).strip().lower() for d in caps["durations"]}
        # 参数严格校验（指令入口）：分辨率/比例/时长错误全部收集后组合报错
        _errors: list[str] = []
        if res_norm not in allowed_res:
            _errors.append(
                f"◆ 分辨率档位不受 {video_model} 支持: {res}。"
                f"支持: {caps['res_label']}"
            )
        if ratio not in allowed_ratio:
            _errors.append(
                f"◆ 长宽比不受 {video_model} 支持: {ratio}。"
                f"支持: {self._fmt_ratio_list(caps['ratio'])}"
            )
        if dur_norm not in allowed_durs:
            _errors.append(
                f"◆ 视频时长不受 {video_model} 支持: {video_duration}。"
                f"支持的时长: {caps['durations_label']}"
            )
        if _errors:
            if len(_errors) == 1:
                yield event.plain_result(f"❌ {_errors[0][1:]}")
            else:
                yield event.plain_result(
                    f"❌ 参数错误（{len(_errors)}项）：\n" + "\n".join(_errors)
                )
            return

        img_w, img_h = None, None
        
        config = AgnesVideoRequestConfig(
            api_base=self.plugin_config.api_base,
            api_key=api_key,
            model=video_model,
            prompt=prompt,
            reference_images=reference_images,
            duration=video_duration,
            proxy=self.plugin_config.proxy or None,
            timeout=int(self.plugin_config.video_request_timeout),
            output_format=video_output_format,
            resolution=res,
            aspect_ratio=ratio,
            width=img_w,
            height=img_h
        )

        asyncio.create_task(self.video_service.run_video_task(event, config))

    @filter.command("Agnes帮助")
    async def cmd_help(self, event: AstrMessageEvent):
        """查看帮助"""
        help_text = """🎨 Agnes 图像与视频生成插件帮助 v2.4.1
━━━━━━━━━━━━
🌸 核心指令：
• 生图 <描述> - 生成图片
• 改图 <描述> - 图生图（需携带或引用图片）
• 生视频 <描述> - 生成视频（支持携带或引用图片）
• Agnes帮助 - 查看此菜单

💡 内联参数（直接跟在描述后）：
• 尺寸1K/2K/4K (生图) - 指定分辨率档
• 尺寸720P/1080P/2K (生视频，按模型支持；3.0-preview 仅 1080P)
• 时长5s/10s/12s/15s (生视频，按模型支持)
• 比例1:1/16:9/4:3/3:2/9:16/4:5/5:4/21:9/3:4/2:3 - 长宽比
• 质量高/中/低/自动 - 附加质量词
• 模型agnes-video-3.0-preview / agnes-video-2.5-flash / agnes-image-2.5-flash 等 - 指定具体模型（也可简写 3.0 / flash / 2.5image）
• 保留原比例 - 自动按参考图原比例生图/视频

📝 示例：
生图 一只粉色的小狐狸 尺寸2K 比例16:9 质量高
改图 把它变成赛博朋克风格 保留原比例
生视频 巨浪拍打礁石 尺寸720p 比例16:9
生视频 雨夜霓虹街头 镜头缓缓推进 模型3.0 时长15s
"""
        yield event.plain_result(help_text)
