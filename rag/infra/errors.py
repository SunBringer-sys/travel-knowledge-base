# -*- coding: utf-8 -*-
"""统一错误码表与业务异常（模块 8 · 基础设施层）。

按模块 8 SPEC §4.2 登记全部错误码（0 / 1001 / 1002 / 2001~2004 / 3001~3004 /
4001 / 4002 / 4005 / 5001~5005），不新增未列过的错误码。

用途：
  - 各路由 / infra 抛 BizError(code, message, http_status)，由 app.py 的全局异常
    处理器转换为统一响应 {code, message, data} + 对应 HTTP 状态；
  - 单独成文件是为了让路由与 app.py 都能 import，且避免循环导入。
"""
from typing import Optional

# 成功码
CODE_OK = 0

# 1xxx 参数校验
CODE_PARAM_INVALID = 1001          # 参数校验失败（非问答域）；未知路径 404 也复用此码（默认口径，待确认）
CODE_NO_FILE = 1002                # 未选择上传文件

# 2xxx 资料/解析
CODE_FILE_FORMAT_UNSUPPORTED = 2001  # 文件格式不支持（仅 .md；PDF 可选）
CODE_FILE_SIZE_INVALID = 2002        # 文件为空或超出大小上限
CODE_FILE_ENCODING_INVALID = 2003    # 文件编码无法识别（仅 UTF-8）
CODE_MATERIAL_NOT_FOUND = 2004       # 资料不存在

# 3xxx 知识单元
CODE_UNIT_NOT_FOUND = 3001           # 知识单元不存在
CODE_UNIT_CANNOT_PUBLISH = 3002      # 当前状态不允许发布
CODE_UNIT_CANNOT_UNPUBLISH = 3003    # 当前状态不允许下架
CODE_INDEX_JOB_RUNNING = 3004        # 索引任务进行中

# 4xxx 问答
CODE_QA_PARAM_INVALID = 4001         # 问答参数校验失败（/api/qa/ask 路由内返回）
CODE_QA_RATE_LIMITED = 4002          # 请求过于频繁（限流）
CODE_QA_INTERNAL = 4005              # 问答链路内部错误（SSE error 事件）

# 管理端登录扩展（管理端登录 + 两级角色 + 租户隔离）：未登录/登录失效
# 说明：为保持模块 8 统一错误码表 ERROR_TABLE 封闭（不新增未登记错误码），401 不作为
#       ERROR_TABLE 新条目，仅作为 HTTP 状态同值码由 routes_auth / 依赖直接返回
#       （统一响应 {code: 401, message, data: null} + HTTP 401）。
CODE_AUTH_REQUIRED = 401             # 未登录或登录已过期（HTTP 401）

# 5xxx 存储/模型依赖
CODE_OBJECT_STORE_FAILED = 5001      # 文件存储（MinIO）写入失败
CODE_BIZ_DB_FAILED = 5002            # 业务库读写失败
CODE_JOB_SUBMIT_FAILED = 5003        # 任务投递失败
CODE_MODEL_GENERATE_FAILED = 5004    # 模型/生成失败（SSE error 事件）
CODE_DEPENDENCY_UNAVAILABLE = 5005   # 依赖服务不可用/超时（SSE error 事件）

# 统一错误码总表：code -> (名称, 默认说明, 流前 HTTP 状态)
# 说明：HTTP 状态口径为默认值；4005/5004/5005 为 SSE 流内 error 事件（HTTP 200 流内），
# 因此默认 HTTP 状态记为 200。
ERROR_TABLE = {
    CODE_PARAM_INVALID: ("参数校验失败", "参数校验失败", 400),
    CODE_NO_FILE: ("未选择上传文件", "未选择上传文件", 400),
    CODE_FILE_FORMAT_UNSUPPORTED: ("文件格式不支持", "文件格式不支持（仅支持 .md；PDF 可选）", 400),
    CODE_FILE_SIZE_INVALID: ("文件为空或超出大小上限", "文件为空或超出大小上限", 400),
    CODE_FILE_ENCODING_INVALID: ("文件编码无法识别", "文件编码无法识别（仅接受 UTF-8 文本）", 400),
    CODE_MATERIAL_NOT_FOUND: ("资料不存在", "资料不存在", 404),
    CODE_UNIT_NOT_FOUND: ("知识单元不存在", "知识单元不存在", 404),
    CODE_UNIT_CANNOT_PUBLISH: ("当前状态不允许发布", "当前状态不允许发布", 409),
    CODE_UNIT_CANNOT_UNPUBLISH: ("当前状态不允许下架", "当前状态不允许下架", 409),
    CODE_INDEX_JOB_RUNNING: ("索引任务进行中", "索引任务进行中，请稍候", 409),
    CODE_QA_PARAM_INVALID: ("问答参数校验失败", "参数校验失败", 400),
    CODE_QA_RATE_LIMITED: ("请求过于频繁", "请求过于频繁，请稍后再试", 429),
    CODE_QA_INTERNAL: ("问答链路内部错误", "服务异常，请稍后重试", 200),
    CODE_OBJECT_STORE_FAILED: ("文件存储写入失败", "文件存储失败，请重试", 500),
    CODE_BIZ_DB_FAILED: ("业务库读写失败", "业务库读写失败，请重试", 500),
    CODE_JOB_SUBMIT_FAILED: ("任务投递失败", "任务提交失败，请重试", 500),
    CODE_MODEL_GENERATE_FAILED: ("模型/生成失败", "回答生成失败，请稍后重试", 200),
    CODE_DEPENDENCY_UNAVAILABLE: ("依赖服务不可用/超时", "依赖服务不可用，请稍后重试", 200),
}


class BizError(Exception):
    """业务异常：携带统一错误码、可读中文消息与 HTTP 状态。

    用法：
        raise BizError(CODE_MATERIAL_NOT_FOUND)                 # 用错误码表默认说明与状态
        raise BizError(CODE_UNIT_CANNOT_PUBLISH, "当前状态不可发布，请刷新后重试")
    由 app.py 全局异常处理器转换为 {code, message, data: null} + HTTP 状态。
    """

    def __init__(self, code: int, message: Optional[str] = None, http_status: Optional[int] = None):
        """初始化业务异常。

        参数：
            code: 统一错误码（必须已在 ERROR_TABLE 登记）
            message: 可读中文提示；None 时取错误码表默认说明
            http_status: HTTP 状态码；None 时取错误码表默认状态
        """
        name, default_message, default_status = ERROR_TABLE.get(
            code, ("未知错误", "服务异常，请稍后重试", 500)
        )
        self.code = code
        self.message = message or default_message
        self.http_status = http_status if http_status is not None else default_status
        # 调用 Exception 初始化，便于日志记录
        super().__init__("[%s] %s" % (code, self.message))


class GatewayError(BizError):
    """模型/依赖网关异常（5xxx 域）：llm/embedding/rerank 网关调用失败时抛出。

    默认 code=5005（依赖服务不可用/超时）；生成失败可用 5004。
    由编排层（模块 7）捕获后映射为 QueryResult.error / SSE error 事件。
    """

    def __init__(self, code: int = CODE_DEPENDENCY_UNAVAILABLE, message: Optional[str] = None):
        """初始化网关异常；默认 5005 依赖不可用/超时。"""
        # 网关错误属于流内错误，默认 HTTP 状态 200（由 SSE error 事件承载）
        super().__init__(code, message, http_status=200)


__all__ = [
    "CODE_OK",
    "CODE_PARAM_INVALID",
    "CODE_NO_FILE",
    "CODE_FILE_FORMAT_UNSUPPORTED",
    "CODE_FILE_SIZE_INVALID",
    "CODE_FILE_ENCODING_INVALID",
    "CODE_MATERIAL_NOT_FOUND",
    "CODE_UNIT_NOT_FOUND",
    "CODE_UNIT_CANNOT_PUBLISH",
    "CODE_UNIT_CANNOT_UNPUBLISH",
    "CODE_INDEX_JOB_RUNNING",
    "CODE_QA_PARAM_INVALID",
    "CODE_QA_RATE_LIMITED",
    "CODE_QA_INTERNAL",
    "CODE_AUTH_REQUIRED",
    "CODE_OBJECT_STORE_FAILED",
    "CODE_BIZ_DB_FAILED",
    "CODE_JOB_SUBMIT_FAILED",
    "CODE_MODEL_GENERATE_FAILED",
    "CODE_DEPENDENCY_UNAVAILABLE",
    "ERROR_TABLE",
    "BizError",
    "GatewayError",
]
