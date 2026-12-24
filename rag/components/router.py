# -*- coding: utf-8 -*-
"""Router 路由器组件（模块 7 · 在线查询链；用户端优化扩展：natural 闲聊直答）。

职责（模块 7 SPEC §4.3 / §5.1 第 2 步 / 用户端优化扩展）：
  - `route(q, subs) -> RoutePlan`：输出策略（direct / retrieve / clarify / abstain）
    与召回参数（lanes / k_per_lane / top_n / token_budget）；
  - 默认召回参数：`lanes=["dense","sparse"]`、`k_per_lane=20`、`top_n=5`、
    `token_budget=4000`（D12，可配置、待评测校准）；只读取已登记的 `retrieval.*` 配置；
  - 支持显式构造参数（`strategy` / `abstain_keywords`）指定 `abstain` 分支（默认不启用）；
  - 扩展：`direct` 策略用于自然闲聊/寒暄（问候、感谢、身份询问、告别、情绪倾诉、
    讲笑话、安慰鼓励、日常闲聊、陪聊请求、简短附和追问），由 LLM 结合 history 生成回复；
  - 保护知识库问答：
      1) 带旅游知识诉求的问题（交通/景点/线路/美食/酒店/某地怎么玩/怎么去/住哪/吃什么等）
         即使前面带“你好”等问候，也一律走 retrieve；
      2) 明显超范围的知识/任务类问题（写代码、翻译、医疗诊断、法律、股票、实时新闻、作业等）
         一律走 retrieve，交由既有检索/拒答链路处理，不进 direct；
      3) 规则优先；规则无法判断的非旅游短句可用 llm_gateway 做轻量意图判断（只输出
         direct/retrieve），LLM 不可用或失败时回退 retrieve，不阻塞问答。
  - 兼容：显式构造 `strategy="direct"` / `"clarify"` 仍不生效（回退 retrieve），保留既有测试口径。

边界：本组件只 import `rag.contracts`、`rag.infra`，不 import 其他组件。
"""
import re
from typing import Any, Optional

from rag.contracts.history import normalize_history
from rag.contracts.models import (
    STRATEGY_ABSTAIN,
    STRATEGY_DIRECT,
    STRATEGY_RETRIEVE,
    Query,
    RoutePlan,
    SubQuery,
)
from rag.infra.config import get_settings
from rag.infra.logging import get_logger

logger = get_logger("router")

# 默认召回路线（总纲 D12）
DEFAULT_LANES = ["dense", "sparse"]
# 默认召回参数（总纲 D12，可配置、待评测校准）
DEFAULT_K_PER_LANE = 20
DEFAULT_TOP_N = 5
DEFAULT_TOKEN_BUDGET = 4000

# 项目根目录（rag/components/router.py → 上三级）
import os

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 路由意图判断提示词模板路径（resources/prompts/router.md）
_PROMPT_PATH = os.path.join(_PROJECT_ROOT, "resources", "prompts", "router.md")

# ---------------------------------------------------------------------------
# 规则词表（规则优先；词表只做意图提示，不参与检索过滤）
# ---------------------------------------------------------------------------
# 旅游知识诉求词：命中即必须走 retrieve（即使前面带问候）
_TRAVEL_KNOWLEDGE_WORDS = (
    "交通", "景点", "景区", "线路", "线路推荐", "路线", "行程", "攻略", "几日游", "几日",
    "美食", "小吃", "餐厅", "火锅", "川菜", "吃货", "特产",
    "酒店", "住宿", "民宿", "宾馆", "住哪", "住在", "住哪个", "住哪里", "住宿推荐",
    "怎么去", "怎么玩", "怎么走", "怎么安排", "怎么坐车", "怎么换乘", "怎么选", "去哪儿", "去哪里玩",
    "好玩", "游玩", "游览", "游玩看点", "好玩吗", "门票", "开放时间", "营业时间", "预约",
    "地铁", "公交", "机场", "高铁", "火车", "动车", "航班", "车站", "火车站", "打车", "租车",
    "自驾", "换乘", "磁悬浮", "轮渡", "长途",
    "旅游", "旅行", "出游", "度假", "自由行", "跟团", "打卡", "亲子游", "一日游", "三日游", "两日游",
    "攻略", "票价", "多少钱", "多远", "多久", "几天",
    # 演示资料覆盖的城市 / 地标名称
    "上海", "杭州", "成都", "北京", "西安", "南京", "苏州", "广州", "深圳", "重庆", "厦门", "三亚",
    "西湖", "外滩", "浦东", "虹桥", "迪士尼", "南京路", "陆家嘴", "豫园", "城隍庙", "人民广场",
    "龙阳路", "宽窄巷子", "武侯祠", "锦里", "春熙路", "太古里", "都江堰", "青城山", "大熊猫",
    "文殊院", "东郊记忆", "雷峰塔", "苏堤", "断桥", "灵隐寺", "飞来峰", "花港观鱼", "柳浪闻莺",
    "湖滨", "南山路", "武林广场", "西溪", "浙江", "四川",
)

# 明显超范围的知识/任务类词：命中即走 retrieve（由原检索/拒答链路处理，不进 direct）
_OUT_OF_SCOPE_WORDS = (
    # 编程/技术任务
    "写代码", "代码", "编程", "程序", "python", "java", "javascript", "sql", "html", "css", "c++",
    "函数", "算法", "debug", "报错", "脚本", "爬虫", "数据库", "服务器", "接口",
    # 翻译
    "翻译", "英文", "英语翻译", "日文", "韩文",
    # 医疗
    "诊断", "症状", "看病", "吃什么药", "吃什么药好", "药方", "处方", "感冒", "发烧", "头疼", "头痛",
    "医院", "医生", "手术", "疫苗", "体检", "病",
    # 法律
    "法律", "律师", "起诉", "合同", "赔偿", "违法", "犯罪", "离婚", "继承", "劳动仲裁",
    # 金融/股票
    "股票", "基金", "理财", "投资", "期货", "汇率", "证券", "开户", "涨停", "跌停", "比特币", "彩票",
    # 实时新闻/实时数据
    "新闻", "实时", "最新消息", "热搜", "股价", "汇率", "天气预报", "彩票开奖",
    # 作业/学术
    "作业", "数学题", "解方程", "微积分", "论文", "考试题", "写作文", "作文",
)

# 闲聊：问候
_GREETING_RE = re.compile(
    r"^(你好|您好|嗨|hi|hello|hey|哈喽|哈啰|早上好|上午好|中午好|下午好|晚上好|早安|晚安好|在吗|在不在|"
    r"有人吗|问个好)[\s!！。.~～,，?？]*$", re.IGNORECASE)
# 闲聊：感谢
_THANKS_RE = re.compile(
    r"^(谢谢|谢谢你|谢谢您|感谢|感谢你|多谢|谢啦|谢了|thanks|thank you|thx|辛苦啦|辛苦了|"
    r"太感谢了?|非常感谢|好的谢谢|好的感谢)[\s!！。.~～,，]*$", re.IGNORECASE)
# 闲聊：身份询问
_IDENTITY_RE = re.compile(
    r"^(你是谁|你叫什么|你叫什么名字|你是什么|你是哪位|介绍一下你|介绍下你自己|自我介绍|"
    r"你能做什么|你会什么|你可以做什么|你能干嘛|你能干什么|你是机器人吗|你是ai吗|你是人工智能吗|"
    r"你是真人吗|你是人类吗)[\s!！。.~～,，?？]*$", re.IGNORECASE)
# 闲聊：告别
_FAREWELL_RE = re.compile(
    r"^(再见|拜拜|byebye|bye|晚安|回头见|下次见|我走了|先走了|拜拜了|一会儿见|待会儿见|"
    r"明天见)[\s!！。.~～,，]*$", re.IGNORECASE)
# 闲聊：情绪倾诉 / 寒暄 / 讲笑话 / 安慰鼓励 / 陪聊 / 日常闲聊
_CHAT_CONTAINS = (
    "讲个笑话", "说个笑话", "讲笑话", "来个笑话", "说个段子", "讲个段子", "笑话",
    "安慰我", "安慰一下", "鼓励我", "鼓励一下", "夸夸我", "夸一下我", "给我打气", "加油打气",
    "陪我聊", "陪我说", "陪我说话", "聊聊天", "聊会儿", "聊聊吧", "陪我一会儿", "陪我", "在干嘛",
    "在干什么", "干嘛呢", "吃了吗", "吃饭了吗", "你吃饭了", "你喜欢什么", "你多大了", "你几岁",
    "你是男", "你是女", "你来自哪里", "你叫什么名字", "你住在哪", "今天怎么样", "今天过得",
    "周末愉快", "好无聊", "好累", "累死了", "我好累", "好难过", "我好难过", "难过死了", "伤心",
    "郁闷", "不开心", "好烦", "烦死了", "焦虑", "压力好大", "压力大", "失眠", "睡不着", "好孤单",
    "好寂寞", "心情不好", "心情很好", "今天好开心", "好开心", "好高兴", "心情不错", "心情很差",
    "有点难过", "好难过", "很难过", "有点伤心", "很伤心", "有点烦", "好焦虑", "很焦虑", "有点累",
    "失恋", "被骂了", "挨批了", "加班", "考试没考好", "难受", "想诉苦", "吐槽", "随便聊聊",
    "随便聊聊吧", "闲聊", "闲聊一下", "聊一聊",
)
# 简短附和 / 追问（整句匹配）
_ACK_RE = re.compile(
    r"^(哈+|呵+|嘿+|嗯+|恩+|哦+|噢+|啊+|好+|好的|好吧|好呀|行|行吧|可以|可以的|是的|对|对的|"
    r"真的吗|真假的|是吗|然后呢|后来呢|接下来呢|还有呢|那呢|为什么呢|为什么|怎么说|继续|继续说|"
    r"展开说说|说说看|再说说|讲讲|再来一个|再讲一个|再来一个吧|换一个|还有吗|有意思|厉害了|厉害|"
    r"不错|哇+|哇塞|666|牛|可以啊|懂了|明白了|原来如此|这样啊|哈哈哈)"
    r"[哈嗯哦啊呀呢吧嘛啦了的]*(?:[!！。.~～?？,，、\s])*$", re.IGNORECASE)

# 追问继续走的短句最大长度（上一轮闲聊后，短追问继续 direct）
_CONTINUATION_MAX_LEN = 24
# 规则无法判断时交给 LLM 的短句最大长度
_LLM_INTENT_MAX_LEN = 20
# 意图判断缓存上限（同一实例内避免重复调用 LLM）
_INTENT_CACHE_MAX = 256


def _load_router_prompt() -> str:
    """读取路由意图判断提示词模板（去掉文件头注释行）；文件缺失时返回内置兜底。"""
    try:
        with open(_PROMPT_PATH, "r", encoding="utf-8") as fh:
            content = fh.read()
        lines = [ln for ln in content.splitlines() if not ln.startswith("# ")]
        text = "\n".join(lines).strip()
        if text:
            return text
    except Exception:
        pass
    return ("你是旅游知识库的路由助手。判断用户短句是闲聊还是需要检索知识库，只输出 direct 或 retrieve：\n"
            "用户消息：{question}")


def _strip_punct(text: str) -> str:
    """去掉首尾空白与常见标点（用于规则匹配）。"""
    return str(text or "").strip().strip(" \t\r\n!！。.~～,，?？、:：;；\"'“”‘’")


class RuleRouter:
    """规则路由器：默认 retrieve + D12 参数；扩展基于规则（+可选轻量 LLM 意图判断）的闲聊 direct。"""

    def __init__(
        self,
        strategy: Optional[str] = None,
        abstain_keywords: Optional[list] = None,
        settings: Optional[Any] = None,
        gateway: Optional[Any] = None,
    ):
        """初始化路由器。

        参数：
            strategy: 显式指定策略（仅 retrieve / abstain 生效；不从配置读取）
            abstain_keywords: 触发 abstain 的关键词列表（仅构造注入；不从配置读取）
            settings: 可注入配置对象；None 时取当前配置
            gateway: 可注入的大模型网关（需实现 chat(messages) -> str；仅用于规则无法判断的短句意图判断，
                     None 时在真正需要时取 get_llm_gateway()）
        """
        self._strategy = strategy
        self._abstain_keywords = abstain_keywords
        self._settings = settings
        self._gateway = gateway
        # 意图判断结果缓存：文本 → "direct"/"retrieve"（限制容量，避免无限增长）
        self._intent_cache: dict = {}

    def _get_settings(self) -> Any:
        """获取配置对象（注入优先）。"""
        return self._settings if self._settings is not None else get_settings()

    def _get_gateway(self) -> Any:
        """获取大模型网关（注入优先，未注入时懒加载模块级网关）。"""
        if self._gateway is not None:
            return self._gateway
        from rag.infra.llm_gateway import get_llm_gateway

        return get_llm_gateway()

    # ------------------------------------------------------------------
    # 词表/规则判断
    # ------------------------------------------------------------------
    @staticmethod
    def _has_any(text: str, words: tuple) -> bool:
        """文本是否包含任一关键词（英文词按小写包含匹配）。"""
        low = str(text or "").lower()
        for word in words:
            if word and str(word).lower() in low:
                return True
        return False

    def _has_travel_intent(self, text: str) -> bool:
        """是否带旅游知识诉求（命中任一词即必须走 retrieve）。"""
        return self._has_any(text, _TRAVEL_KNOWLEDGE_WORDS)

    def _is_out_of_scope(self, text: str) -> bool:
        """是否明显超范围的知识/任务类问题（仍走 retrieve/拒答，不进 direct）。"""
        return self._has_any(text, _OUT_OF_SCOPE_WORDS)

    def _rule_chat_kind(self, text: str) -> Optional[str]:
        """规则判断是否为闲聊 → 返回闲聊类别（greeting/thanks/identity/farewell/chat/ack）或 None。

        前置保护：带旅游知识诉求或明显超范围的问题一律返回 None（不进 direct）。
        """
        raw = _strip_punct(text)
        if not raw:
            return None
        # 保护知识库问答：旅游知识诉求 / 超范围任务问题优先走 retrieve
        if self._has_travel_intent(raw) or self._is_out_of_scope(raw):
            return None
        if _GREETING_RE.match(raw):
            return "greeting"
        if _THANKS_RE.match(raw):
            return "thanks"
        if _IDENTITY_RE.match(raw):
            return "identity"
        if _FAREWELL_RE.match(raw):
            return "farewell"
        # 情绪倾诉/寒暄/笑话/安慰/陪聊等：含关键词且句子不长（避免长段业务描述误判）
        if len(raw) <= 40 and self._has_any(raw, _CHAT_CONTAINS):
            return "chat"
        # 简短附和/追问
        if len(raw) <= 20 and _ACK_RE.match(raw):
            return "ack"
        return None

    def _llm_intent(self, text: str) -> str:
        """规则无法判断的非旅游短句：用 llm_gateway 做轻量意图判断（只输出 direct/retrieve）。

        返回 "direct" 或 "retrieve"；任何异常/未配置模型/输出非法都回退 "retrieve"，绝不阻塞问答。
        """
        raw = _strip_punct(text)
        if not raw:
            return STRATEGY_RETRIEVE
        cached = self._intent_cache.get(raw)
        if cached:
            return cached
        settings = self._get_settings()
        # 未配置模型时不做无意义的网络调用，直接回退 retrieve
        try:
            if not str(settings.get("llm.model") or "").strip() and not str(settings.get("llm.api_key") or "").strip():
                return STRATEGY_RETRIEVE
        except Exception:
            pass
        try:
            prompt = _load_router_prompt().replace("{question}", raw)
            reply = str(self._get_gateway().chat([{"role": "user", "content": prompt}]) or "")
            # 只认输出中出现的第一个 direct / retrieve 英文词（忽略大小写）
            low = reply.strip().lower()
            decision = STRATEGY_RETRIEVE
            if "direct" in low and ("retrieve" not in low or low.index("direct") < low.index("retrieve")):
                decision = STRATEGY_DIRECT
            # 缓存（容量上限保护）
            if len(self._intent_cache) >= _INTENT_CACHE_MAX:
                self._intent_cache.clear()
            self._intent_cache[raw] = decision
            return decision
        except Exception as exc:
            # LLM 失败：回退 retrieve（不阻塞问答）
            logger.warning("路由 LLM 意图判断失败，回退 retrieve：%s" % type(exc).__name__)
            return STRATEGY_RETRIEVE

    def _is_chat_text(self, text: str) -> bool:
        """判断一段文本是否为闲聊（规则优先；规则无法判断的非旅游短句走轻量 LLM 意图判断）。"""
        raw = _strip_punct(text)
        if not raw:
            return False
        if self._has_travel_intent(raw) or self._is_out_of_scope(raw):
            return False
        if self._rule_chat_kind(raw) is not None:
            return True
        if len(raw) <= _LLM_INTENT_MAX_LEN:
            return self._llm_intent(raw) == STRATEGY_DIRECT
        return False

    def _is_chat_continuation(self, text: str, history: list) -> bool:
        """上一轮也是闲聊（结合 history）时，当前简短追问/附和继续走 direct。"""
        raw = _strip_punct(text)
        if not raw or len(raw) > _CONTINUATION_MAX_LEN:
            return False
        # 当前带旅游知识诉求或超范围问题：不当作闲聊继续
        if self._has_travel_intent(raw) or self._is_out_of_scope(raw):
            return False
        if not history:
            return False
        # 找最近一条 user 消息作为上一轮问题；需要其后存在 assistant 回复
        last_user_index = -1
        for idx in range(len(history) - 1, -1, -1):
            if str((history[idx] or {}).get("role") or "") == "user":
                last_user_index = idx
                break
        if last_user_index < 0:
            return False
        has_assistant_after = any(
            str((history[idx] or {}).get("role") or "") == "assistant"
            for idx in range(last_user_index + 1, len(history))
        )
        if not has_assistant_after:
            return False
        prev_text = str((history[last_user_index] or {}).get("content") or "")
        if not self._is_chat_text(prev_text):
            return False
        # 上一轮是闲聊：当前为简短追问/附和（规则命中）或短句无知识诉求 → 继续 direct
        if self._rule_chat_kind(raw) is not None:
            return True
        return len(raw) <= _LLM_INTENT_MAX_LEN

    def _resolve_strategy(self, question: str, history: Optional[list] = None) -> str:
        """确定路由策略：显式构造参数 > abstain 关键词 > 闲聊 direct 规则/追问/LLM > 默认 retrieve。

        说明：
          - 显式 strategy 只认 retrieve / abstain（direct / clarify 仍回退 retrieve，兼容既有口径）；
          - abstain_keywords 命中 → abstain；
          - 闲聊规则命中 → direct；上一轮闲聊后的简短追问 → direct；
          - 其余默认 retrieve（规则无法判断的非旅游短句可经 LLM 轻量判断转 direct）。
        """
        explicit = self._strategy
        if explicit is not None and str(explicit) in (STRATEGY_RETRIEVE, STRATEGY_ABSTAIN):
            return str(explicit)
        keywords = self._abstain_keywords
        if isinstance(keywords, str):
            keywords = [k for k in keywords.split(",") if k.strip()]
        text = str(question or "")
        if keywords:
            for kw in keywords:
                if str(kw).strip() and str(kw).strip() in text:
                    # 问题命中构造注入的 abstain 关键词 → 直接拒答
                    return STRATEGY_ABSTAIN
        clean_history = normalize_history(history or [])
        # 1) 规则闲聊命中（问候/感谢/身份/告别/情绪/陪聊/附和追问）
        if self._rule_chat_kind(text) is not None:
            return STRATEGY_DIRECT
        # 2) 上一轮闲聊后的简短追问继续 direct
        if self._is_chat_continuation(text, clean_history):
            return STRATEGY_DIRECT
        # 3) 规则无法判断的非旅游短句：轻量 LLM 意图判断（失败回退 retrieve）
        raw = _strip_punct(text)
        if raw and len(raw) <= _LLM_INTENT_MAX_LEN and not self._has_travel_intent(raw) \
                and not self._is_out_of_scope(raw):
            return self._llm_intent(raw)
        # 默认 retrieve
        return STRATEGY_RETRIEVE

    def route(self, q: Query, subs: list[SubQuery]) -> RoutePlan:
        """生成路由计划 → RoutePlan（lanes 固定 ["dense","sparse"]，召回参数取 D12 配置）。"""
        settings = self._get_settings()
        history = normalize_history(getattr(q, "history", None) or [])
        strategy = self._resolve_strategy(getattr(q, "text", ""), history)
        # 召回路线：固定默认 ["dense","sparse"]（SPEC T10，不读取未登记的 route.lanes）
        lanes = list(DEFAULT_LANES)
        # D12 默认参数（仅读取已登记的 retrieval.* 配置，可配置、待评测校准）
        k_per_lane = settings.get_int("retrieval.k_per_lane", DEFAULT_K_PER_LANE)
        top_n = settings.get_int("retrieval.top_n", DEFAULT_TOP_N)
        token_budget = settings.get_int("retrieval.token_budget", DEFAULT_TOKEN_BUDGET)
        # 参数越界保护：回退默认值
        if k_per_lane <= 0:
            k_per_lane = DEFAULT_K_PER_LANE
        if top_n <= 0:
            top_n = DEFAULT_TOP_N
        if token_budget <= 0:
            token_budget = DEFAULT_TOKEN_BUDGET
        return RoutePlan(
            strategy=strategy,
            lanes=lanes,
            k_per_lane=k_per_lane,
            top_n=top_n,
            token_budget=token_budget,
        )


__all__ = [
    "DEFAULT_LANES",
    "DEFAULT_K_PER_LANE",
    "DEFAULT_TOP_N",
    "DEFAULT_TOKEN_BUDGET",
    "RuleRouter",
]
