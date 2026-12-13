from pydantic import BaseModel, Field
import requests
import json
import base64
import datetime
import hashlib
import hmac
import os
import sys
import asyncio
from typing import Dict, Any, Optional, List
import logging

# 配置日志
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("volcengine_video_pipe")

class Pipe:
    class Valves(BaseModel):
        # API 密钥，用于访问火山引擎API
        ACCESS_KEY: str = Field(default="", description="火山引擎访问密钥ID (AK)")
        SECRET_KEY: str = Field(default="", description="火山引擎访问密钥密码 (SK)")
        
        # API服务器地址，默认为火山引擎视觉服务API地址
        API_SERVER: str = Field(
            default="https://visual.volcengineapi.com", 
            description="火山引擎API服务器地址"
        )
        
        # 区域和服务信息，用于API请求头
        REGION: str = Field(default="cn-north-1", description="API区域")
        SERVICE: str = Field(default="cv", description="API服务名称")
        
        # 版本信息
        VERSION: str = Field(default="2022-08-31", description="API版本")

    def __init__(self, self_id=None):
        self.valves = self.Valves()
        self.self_id = self_id
    
    # 定义多个模型，支持文生视频和图生视频
    def pipes(self):
        return [
            {"id": "volcengine_text2video", "name": "火山引擎-文生视频"},
            {"id": "volcengine_image2video", "name": "火山引擎-图生视频"}
        ]
    
    # 核心处理函数 - 异步实现
    async def pipe(self, body: dict, __user__=None, __event_emitter__=None):
        try:
            # 输出接收到的完整请求体
            await __event_emitter__(
                {
                    "type": "message",
                    "data": {"content": f"收到请求体: {json.dumps(body, ensure_ascii=False)}"},
                }
            )
            
            # 检查API密钥是否已设置
            if not self.valves.ACCESS_KEY or not self.valves.SECRET_KEY:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": "错误：请在Valves中设置ACCESS_KEY和SECRET_KEY", "done": True},
                    }
                )
                return "错误：请在Valves中设置ACCESS_KEY和SECRET_KEY"
            
            # 获取提示词 - 尝试多种可能的字段名
            prompt = None
            # 尝试从messages中获取最后一条用户消息
            if "messages" in body and isinstance(body["messages"], list) and body["messages"]:
                for msg in reversed(body["messages"]):
                    if msg.get("role") == "user" and "content" in msg:
                        prompt = msg["content"]
                        break
            
            # 如果messages中没有找到，尝试直接从prompt字段获取
            if not prompt and "prompt" in body:
                prompt = body["prompt"]
            
            # 如果还是没有，尝试从content字段获取
            if not prompt and "content" in body:
                prompt = body["content"]
                
            # 如果所有尝试都失败，使用测试提示词
            if not prompt:
                prompt = "一只可爱的小猫在草地上玩耍"
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": f"未找到提示词，使用测试提示词: '{prompt}'"},
                    }
                )
            else:
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": f"使用提示词: '{prompt}'"},
                    }
                )
            
            # 初始状态更新
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": "开始生成视频...", "done": False},
                }
            )
            
            # 获取模型ID
            model_id = None
            if "model" in body:
                if isinstance(body["model"], dict) and "id" in body["model"]:
                    model_id = body["model"]["id"]
                elif isinstance(body["model"], str):
                    model_id = body["model"]
            
            # 输出模型ID信息
            await __event_emitter__(
                {
                    "type": "message",
                    "data": {"content": f"接收到的模型ID: {model_id}"},
                }
            )
            
            # 如果没有指定模型，默认使用文生视频
            if not model_id:
                model_id = "volcengine_text2video"
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": "未指定模型，默认使用文生视频模式"},
                    }
                )
            
            # 如果有上传的图片，获取图片数据
            image_data = None
            if "files" in body and body["files"]:
                for file in body["files"]:
                    if file.get("type", "").startswith("image/"):
                        image_data = file.get("data", "")
                        await __event_emitter__(
                            {
                                "type": "message",
                                "data": {"content": "已接收上传的图片，准备进行图生视频..."},
                            }
                        )
                        break
            
            # 根据模型类型调用不同的API
            # 支持多种可能的模型ID格式
            if "text2video" in model_id.lower() or "文生视频" in model_id:
                return await self._text_to_video(prompt, __event_emitter__)
            elif "image2video" in model_id.lower() or "图生视频" in model_id:
                if not image_data:
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": "错误：图生视频需要上传图片", "done": True},
                        }
                    )
                    return "错误：图生视频需要上传图片"
                return await self._image_to_video(prompt, image_data, __event_emitter__)
            else:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": f"错误：不支持的模型: {model_id}", "done": True},
                    }
                )
                return f"错误：不支持的模型: {model_id}"
                
        except Exception as e:
            error_msg = f"处理请求时出错: {str(e)}"
            logger.exception(error_msg)
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": error_msg, "done": True},
                }
            )
            return f"错误: {error_msg}"
    
    # 文生视频API调用 - 异步实现
    async def _text_to_video(self, prompt, __event_emitter__):
        try:
            # 使用简化的API调用方式，直接使用AK/SK作为参数
            # 准备请求参数
            url = f"{self.valves.API_SERVER}"
            
            # 构建请求体
            req_body = {
                "Action": "CVSync2AsyncSubmitTask",
                "Version": self.valves.VERSION,
                "Region": self.valves.REGION,
                "AccessKey": self.valves.ACCESS_KEY,
                "SecretKey": self.valves.SECRET_KEY,
                "req_key": "jimeng_vgfm_t2v_l20",
                "prompt": prompt,
                "aspect_ratio": "16:9",
                "width": 1280,
                "height": 720,
                "negative_prompt": "Worst quality, Low quality, Low res, Blurry"
            }
            
            # 输出请求详情（不包含敏感信息）
            req_body_log = {**req_body}
            req_body_log.pop("AccessKey", None)
            req_body_log.pop("SecretKey", None)
            
            await __event_emitter__(
                {
                    "type": "message",
                    "data": {"content": f"发送API请求: URL={url}, 请求体={json.dumps(req_body_log, ensure_ascii=False)}"},
                }
            )
            
            # 发送请求
            try:
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json"
                }
                
                response = requests.post(url, headers=headers, json=req_body, timeout=30)
                
                # 输出响应详情
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": f"API响应: 状态码={response.status_code}, 响应体={response.text}"},
                    }
                )
                
                # 如果请求失败，返回错误
                if response.status_code != 200:
                    error_msg = f"API请求失败，状态码: {response.status_code}, 响应: {response.text}"
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": error_msg, "done": True},
                        }
                    )
                    return f"错误: {error_msg}"
                
                # 解析响应
                result = response.json()
                
                # 检查是否成功
                if result.get("code") != 10000:
                    error_msg = f"API调用失败: {result.get('message', '未知错误')}"
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": error_msg, "done": True},
                        }
                    )
                    return f"错误: {error_msg}"
                
                # 获取任务ID
                task_id = result.get("data", {}).get("task_id", "")
                if not task_id:
                    error_msg = "未能获取任务ID"
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": error_msg, "done": True},
                        }
                    )
                    return f"错误: {error_msg}"
                
                # 进度更新
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": f"任务已提交，任务ID: {task_id}，正在等待处理结果..."},
                    }
                )
                
                # 查询任务结果
                return await self._query_task_result(task_id, __event_emitter__)
                
            except Exception as e:
                error_msg = f"API请求异常: {str(e)}"
                logger.exception(error_msg)
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": error_msg, "done": True},
                    }
                )
                return f"错误: {error_msg}"
                
        except Exception as e:
            error_msg = f"文生视频API调用失败: {str(e)}"
            logger.exception(error_msg)
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": error_msg, "done": True},
                }
            )
            return f"错误: {error_msg}"
    
    # 图生视频API调用 - 异步实现
    async def _image_to_video(self, prompt, image_data, __event_emitter__):
        try:
            # 使用简化的API调用方式，直接使用AK/SK作为参数
            # 准备请求参数
            url = f"{self.valves.API_SERVER}"
            
            # 构建请求体
            req_body = {
                "Action": "CVSync2AsyncSubmitTask",
                "Version": self.valves.VERSION,
                "Region": self.valves.REGION,
                "AccessKey": self.valves.ACCESS_KEY,
                "SecretKey": self.valves.SECRET_KEY,
                "req_key": "vgfm_i2v_l20",
                "prompt": prompt,
                "input_image_url": image_data,  # 使用OpenWebUI上传的图片数据
                "aspect_ratio": "keep_ratio",  # 图生视频通常保持原图比例
                "negative_prompt": "Worst quality, Low quality, Low res, Blurry"
            }
            
            # 输出请求详情（不包含敏感信息和图片数据）
            req_body_log = {**req_body}
            req_body_log.pop("AccessKey", None)
            req_body_log.pop("SecretKey", None)
            req_body_log["input_image_url"] = "[图片数据已省略]"
            
            await __event_emitter__(
                {
                    "type": "message",
                    "data": {"content": f"发送API请求: URL={url}, 请求体={json.dumps(req_body_log, ensure_ascii=False)}"},
                }
            )
            
            # 发送请求
            try:
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json"
                }
                
                response = requests.post(url, headers=headers, json=req_body, timeout=30)
                
                # 输出响应详情
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": f"API响应: 状态码={response.status_code}, 响应体={response.text}"},
                    }
                )
                
                # 如果请求失败，返回错误
                if response.status_code != 200:
                    error_msg = f"API请求失败，状态码: {response.status_code}, 响应: {response.text}"
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": error_msg, "done": True},
                        }
                    )
                    return f"错误: {error_msg}"
                
                # 解析响应
                result = response.json()
                
                # 检查是否成功
                if result.get("code") != 10000:
                    error_msg = f"API调用失败: {result.get('message', '未知错误')}"
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": error_msg, "done": True},
                        }
                    )
                    return f"错误: {error_msg}"
                
                # 获取任务ID
                task_id = result.get("data", {}).get("task_id", "")
                if not task_id:
                    error_msg = "未能获取任务ID"
                    await __event_emitter__(
                        {
                            "type": "status",
                            "data": {"description": error_msg, "done": True},
                        }
                    )
                    return f"错误: {error_msg}"
                
                # 进度更新
                await __event_emitter__(
                    {
                        "type": "message",
                        "data": {"content": f"任务已提交，任务ID: {task_id}，正在等待处理结果..."},
                    }
                )
                
                # 查询任务结果
                return await self._query_task_result(task_id, __event_emitter__)
                
            except Exception as e:
                error_msg = f"API请求异常: {str(e)}"
                logger.exception(error_msg)
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": error_msg, "done": True},
                    }
                )
                return f"错误: {error_msg}"
                
        except Exception as e:
            error_msg = f"图生视频API调用失败: {str(e)}"
            logger.exception(error_msg)
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": error_msg, "done": True},
                }
            )
            return f"错误: {error_msg}"
    
    # 查询任务结果 - 异步实现
    async def _query_task_result(self, task_id, __event_emitter__):
        try:
            # 使用简化的API调用方式，直接使用AK/SK作为参数
            # 准备请求参数
            url = f"{self.valves.API_SERVER}"
            
            # 构建请求体
            req_body = {
                "Action": "CVSync2AsyncGetResult",
                "Version": self.valves.VERSION,
                "Region": self.valves.REGION,
                "AccessKey": self.valves.ACCESS_KEY,
                "SecretKey": self.valves.SECRET_KEY,
                "req_key": "jimeng_vgfm_t2v_l20",
                "task_id": task_id
            }
            
            # 输出请求详情（不包含敏感信息）
            req_body_log = {**req_body}
            req_body_log.pop("AccessKey", None)
            req_body_log.pop("SecretKey", None)
            
            # 最多尝试30次，每次间隔2秒
            max_attempts = 30
            for attempt in range(max_attempts):
                # 进度更新
                if attempt > 0 and attempt % 5 == 0:  # 每5次轮询更新一次进度
                    await __event_emitter__(
                        {
                            "type": "message",
                            "data": {"content": f"视频生成中，已等待 {attempt * 2} 秒..."},
                        }
                    )
                
                # 发送请求
                try:
                    headers = {
                        "Content-Type": "application/json",
                        "Accept": "application/json"
                    }
                    
                    response = requests.post(url, headers=headers, json=req_body, timeout=30)
                    
                    # 每5次输出一次响应详情
                    if attempt % 5 == 0:
                        await __event_emitter__(
                            {
                                "type": "message",
                                "data": {"content": f"轮询响应 #{attempt}: 状态码={response.status_code}, 响应体={response.text}"},
                            }
                        )
                    
                    # 如果请求失败，继续尝试
                    if response.status_code != 200:
                        await asyncio.sleep(2)
                        continue
                    
                    # 解析响应
                    result = response.json()
                    
                    # 检查是否成功
                    if result.get("code") != 10000:
                        error_msg = f"查询任务结果失败: {result.get('message', '未知错误')}"
                        await __event_emitter__(
                            {
                                "type": "status",
                                "data": {"description": error_msg, "done": True},
                            }
                        )
                        return f"错误: {error_msg}"
                    
                    # 获取任务状态
                    status = result.get("data", {}).get("status", "")
                    
                    # 如果任务完成
                    if status == "done":
                        # 获取视频URL
                        video_url = result.get("data", {}).get("video_url", "")
                        if not video_url:
                            error_msg = "未能获取视频URL"
                            await __event_emitter__(
                                {
                                    "type": "status",
                                    "data": {"description": error_msg, "done": True},
                                }
                            )
                            return f"错误: {error_msg}"
                        
                        # 成功状态更新
                        await __event_emitter__(
                            {
                                "type": "status",
                                "data": {"description": "视频生成成功!", "done": True},
                            }
                        )
                        
                        # 返回视频信息
                        await __event_emitter__(
                            {
                                "type": "message",
                                "data": {
                                    "content": (
                                        f"生成的视频:\n"
                                        f"[点击查看视频]({video_url})\n"
                                    )
                                },
                            }
                        )
                        
                        return "视频已成功生成"
                    
                    # 如果任务失败
                    if status == "failed":
                        error_msg = "视频生成失败"
                        await __event_emitter__(
                            {
                                "type": "status",
                                "data": {"description": error_msg, "done": True},
                            }
                        )
                        return f"错误: {error_msg}"
                    
                    # 等待2秒后再次查询
                    await asyncio.sleep(2)
                    
                except Exception as e:
                    error_msg = f"查询请求异常: {str(e)}"
                    logger.exception(error_msg)
                    # 继续尝试下一次轮询
                    await asyncio.sleep(2)
                    continue
            
            # 超过最大尝试次数
            error_msg = "任务处理超时，请稍后查询结果"
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": error_msg, "done": True},
                }
            )
            return f"错误: {error_msg}"
            
        except Exception as e:
            error_msg = f"查询任务结果失败: {str(e)}"
            logger.exception(error_msg)
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": error_msg, "done": True},
                }
            )
            return f"错误: {error_msg}"
