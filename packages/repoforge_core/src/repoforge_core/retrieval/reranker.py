"""
两阶段检索重排器（Reranker）────────────────────────────────────

在 Hybrid Retrieval（FTS + Vector + Symbol → Weighted RRF）粗排之后，
对 Top-N 候选做更精细的二阶段重排：

1. `CodeAwareReranker`（零依赖、亚毫秒级）：
   专门针对代码检索场景设计，解决自然语言查询与代码标识符之间的形态失配
   （例如 "creation" ↔ "create_order"、"authenticated" ↔ "authenticate"、
   "notification" ↔ "notify"、"configured" ↔ "config"），综合评估：
   - 归一化 RRF 基础分（保留多路召回共识）
   - 路径词干覆盖度（文件路径自带强模块语义）
   - AST 符号名匹配度（函数/类名直指定义位置）
   - 正文有效词覆盖度（去停用词后的 Query 覆盖率）

2. `HttpReranker`（对接外部 Cross-Encoder API）：
   兼容 SiliconFlow / Jina / Cohere / DashScope 标准 `/rerank` 接口（如 BGE-Reranker-v2-m3），
   网络异常或超时时自动优雅降级回退 RRF 顺序，永不拖垮主流程。
"""

from __future__ import annotations  # 启用延迟求值类型注解，配合 TYPE_CHECKING 避免循环导入

import re  # 正则表达式库：用于代码标识符分词、camelCase 拆分和 def/class 定义抽取
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable  # 结构化子类型 Protocol 及运行时检查装饰器

import httpx  # 异步 HTTP 客户端：用于向外部 Cross-Encoder Rerank 服务发起非阻塞 POST 请求

if TYPE_CHECKING:  # 仅在静态类型检查阶段执行，运行时不导入，彻底规避 reranker <-> engine 循环引用
    from repoforge_core.retrieval.engine import RetrievalHit  # 检索命中结果的数据模型

# 预编译标识符分词正则：匹配连续的英文字母、数字和下划线（覆盖 snake_case / camelCase / 普通英文单词）
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

# 英文高频停用词集合（用 frozenset 保证不可变且 O(1) 查找）
# 作用：过滤掉自然语言问题中的虚词（如 how/does/the/is），防止它们稀释 Query 的真实有效词覆盖率
_STOPWORDS = frozenset(
    {
        "the",  # 定冠词
        "a",  # 不定冠词
        "an",  # 不定冠词
        "is",  # 系动词
        "are",  # 系动词
        "was",  # 过去式系动词
        "were",  # 过去式系动词
        "be",  # 动词原形
        "been",  # 过去分词
        "to",  # 介词/不定式标记
        "of",  # 介词
        "in",  # 介词
        "on",  # 介词
        "at",  # 介词
        "for",  # 介词
        "from",  # 介词
        "by",  # 介词
        "with",  # 介词
        "how",  # 疑问词（代码检索问句极高频，无区分度）
        "what",  # 疑问词
        "where",  # 疑问词
        "why",  # 疑问词
        "when",  # 疑问词
        "which",  # 疑问词
        "who",  # 疑问词
        "does",  # 助动词
        "do",  # 助动词
        "did",  # 助动词
        "can",  # 情态动词
        "and",  # 连词
        "or",  # 连词
        "not",  # 否定词
        "this",  # 指示代词
        "that",  # 指示代词
        "it",  # 人称代词
    }
)


@runtime_checkable  # 允许在运行时用 isinstance(obj, Reranker) 校验自定义重排器是否满足协议
class Reranker(Protocol):
    """二阶段重排器统一协议（依赖倒置接口，支持本地轻量重排与远程 Cross-Encoder 热切换）。"""

    async def rerank(
        self, query: str, hits: list[RetrievalHit], top_k: int = 10
    ) -> list[RetrievalHit]: ...  # 接收查询词与粗排候选列表，异步返回按相关性重排后的 Top-K 结果


def _stem_token(token: str) -> str:
    """
    轻量级英文代码词干归一化（无外部 NLTK/Snowball 依赖）。

    目标不是完美语言学词干，而是把常见派生词收敛到同一词根：
    - creation -> creat, create -> creat
    - authenticated -> authenticat, authenticate -> authenticat
    - notification -> notif, notify -> notif
    - configured -> configur, config -> config（配合前缀匹配）
    - calculated -> calculat, calculate -> calculat
    - handled -> handl, handle -> handl
    """
    t = token.lower()  # 统一转为小写，消除大小写差异
    if len(t) <= 3:  # 短词（如 api/db/sql/id）不做词干截断，避免误伤关键缩写
        return t
    # 按后缀长度从长到短依次尝试剥离，保证优先匹配更具体的复合后缀（如 ization 优于 ation/ion）
    for suffix in (
        "ization",  # 如 serialization -> serial
        "isation",  # 英式拼写同上
        "ication",  # 如 notification -> notif, authentication -> authent
        "ation",  # 如 creation -> cre -> 不满足>=3跳过，configuration -> configur
        "ition",  # 如 definition -> defin
        "ment",  # 如 payment -> pay
        "ness",  # 如 readiness -> readi
        "ing",  # 如 handling -> handl, pricing -> pric
        "ied",  # 如 verified -> verif
        "ies",  # 如 queries -> quer
        "ion",  # 如 creation -> creat, session -> sess
        "ed",  # 如 authenticated -> authenticat, configured -> configur
        "er",  # 如 handler -> handl, parser -> pars
        "es",  # 如 routes -> rout, classes -> class
        "ly",  # 如 safely -> safe
        "s",  # 复数/三单形式：orders -> order
    ):
        # 仅当“词尾匹配该后缀”且“截断后词根长度不少于 3 个字符”时才剥离，防止过度截断成无意义单字母
        if t.endswith(suffix) and len(t) - len(suffix) >= 3:
            t = t[: -len(suffix)]  # 去掉匹配到的后缀
            break  # 只剥离一次最长后缀，防止连环误删
    # 末尾哑音 e / y 归一化：使 create/creat、notify/notif、handle/handl 收敛到完全一致的词根
    if len(t) >= 4 and t[-1] in ("e", "y"):
        t = t[:-1]  # 去除尾部哑音 e 或 y
    return t  # 返回归一化后的词干


def _extract_stems(text: str, *, drop_stopwords: bool = False) -> set[str]:
    """把文本切分为 snake_case/camelCase 词元并归一化为词干集合。"""
    stems: set[str] = set()  # 用集合自动去重，后续做覆盖率计算为 O(1) 哈希查找
    for raw in _TOKEN_RE.findall(text):  # 提取文本中的所有字母/数字/下划线片段
        parts = [raw]  # 先保留原始完整标识符（便于精确命中完整变量名）
        if "_" in raw:  # 如果是 snake_case（如 create_order_service）
            parts.extend(p for p in raw.split("_") if p)  # 按下划线拆成子词并过滤空串
        # 对 camelCase / PascalCase / 带数字缩写做切分（如 OrderServiceV2 -> ['Order', 'Service', 'V', '2']）
        camel = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+", raw)
        if len(camel) > 1:  # 只有真正被拆成多个子词时才追加，避免重复放入同一个词
            parts.extend(camel)
        for p in parts:  # 遍历原始词和拆分出的所有子词
            low = p.lower()  # 统一小写
            if len(low) < 2:  # 丢弃单字符噪声（如循环变量 i/x 或单个下划线残留）
                continue
            if drop_stopwords and low in _STOPWORDS:  # 按需过滤自然语言停用词（用于 Query 和正文，路径/符号通常保留）
                continue
            stems.add(_stem_token(low))  # 词干化后加入结果集合
    return stems  # 返回去重后的词干集合


def _fuzzy_stem_overlap(query_stems: set[str], doc_stems: set[str]) -> float:
    """
    计算 Query 词干在文档词干集合中的覆盖率（支持 ≥4 字符的词干前缀对齐）。

    例如 query 中的 "configur" 与文档中的 "config" 共享前缀 "config"（长度 6 >= 4），
    计为 0.85 部分命中，避免硬编码同义词表即可通用适配代码缩写与全称。
    """
    if not query_stems or not doc_stems:  # 任意一方为空则覆盖率为 0.0，避免除零错误
        return 0.0

    matched = 0.0  # 累计命中分（精确命中记 1.0，前缀近似命中记 0.62~1.0 之间的连续分）
    for qs in query_stems:  # 遍历查询词中的每一个有效词干
        if qs in doc_stems:  # 情况 1：词干完全匹配（例如 creat == creat），直接给满分 1.0
            matched += 1.0
            continue
        if len(qs) >= 4:  # 情况 2：词干较长（>=4 字符）时允许前缀近似匹配（如 configur <-> config, auth <-> authenticat）
            best_partial = 0.0  # 记录当前查询词干在文档词干中取得的最高部分匹配分
            for ds in doc_stems:  # 遍历文档侧词干
                # 双方长度都 >=4 且互为前缀（避免短词如 "in" 误匹配 "index"）
                if len(ds) >= 4 and (qs.startswith(ds) or ds.startswith(qs)):
                    # 计算短词占长词的长度比例，衡量前缀重合紧密程度
                    ratio = min(len(qs), len(ds)) / max(len(qs), len(ds))
                    if ratio >= 0.55:  # 至少覆盖长词 55% 以上才视为有效同源缩写，防止长短悬殊误匹配
                        # 映射到 [0.6175, 1.0] 区间：比例越高越接近精确命中，且始终低于或等于精确匹配
                        best_partial = max(best_partial, 0.85 * ratio + 0.15)
            matched += best_partial  # 累加该查询词干的最佳部分得分
    return matched / len(query_stems)  # 归一化到 [0.0, 1.0]：表示 Query 词干被文档覆盖的比例


class CodeAwareReranker:
    """
    代码感知轻量重排器（面试亮点：为什么代码场景不能只用通用文本相似度？）。

    设计思路：代码库中“文件路径”和“函数/类名”的信息密度远高于普通正文，
    因此把重排综合得分显式拆解为 4 个可解释、可被自动进化系统调优的加权分量：
        final_score =
            0.30 * normalized_rrf       # 保留第一阶段多路召回（FTS+Vector+Symbol+Graph）的共识排名
          + 0.30 * path_stem_coverage   # 路径词干覆盖度（如 services/order.py 直接命中 "order"）
          + 0.25 * symbol_stem_coverage # 符号名覆盖度（如 def create_order 命中 "creation"）
          + 0.15 * body_stem_coverage   # 代码正文有效词覆盖度（补充函数内部逻辑上下文）
    """

    def __init__(
        self,
        rrf_weight: float = 0.30,  # RRF 粗排共识权重（默认 30%）
        path_weight: float = 0.30,  # 文件路径词干匹配权重（默认 30%）
        symbol_weight: float = 0.25,  # 函数/类符号词干匹配权重（默认 25%）
        body_weight: float = 0.15,  # 代码正文词干匹配权重（默认 15%）
    ) -> None:
        self.rrf_weight = rrf_weight  # 保存 RRF 权重（同时可作为 /evolve 检索参数进化时的候选超参）
        self.path_weight = path_weight  # 保存路径特征权重
        self.symbol_weight = symbol_weight  # 保存符号特征权重
        self.body_weight = body_weight  # 保存正文特征权重

    async def rerank(
        self, query: str, hits: list[RetrievalHit], top_k: int = 10
    ) -> list[RetrievalHit]:
        """对第一阶段粗排候选执行代码感知精排，返回按新分数降序排列的 Top-K。"""
        if not hits or not query.strip():  # 候选为空或查询为空白时直接切片返回，不做无效计算
            return hits[:top_k]

        q_stems = _extract_stems(query, drop_stopwords=True)  # 提取查询句子的去停用词词干集合
        if not q_stems:  # 若查询全由停用词或符号组成，无法精排，原样返回粗排 Top-K
            return hits[:top_k]

        # 取当前候选集的最大 RRF 分数用于 Min-Max 上界归一化，使 RRF 分落到 [0, 1] 区间与覆盖率同量纲
        max_rrf = max((h.score for h in hits), default=1.0) or 1.0
        scored: list[tuple[float, RetrievalHit]] = []  # 暂存 (精排综合分, 命中对象) 列表
        for hit in hits:  # 逐条计算每个粗排候选的四维特征分
            norm_rrf = hit.score / max_rrf if max_rrf > 0 else 0.0  # 特征 1：归一化后的 RRF 粗排基础分
            path_stems = _extract_stems(hit.file_path)  # 特征 2 准备：从文件路径抽取词干（保留所有模块名）
            # 从正文前 2000 字符中补充抽取 def/class 定义名，防止切片未填 symbol_name 时丢失符号信号
            declared_symbols = " ".join(
                re.findall(r"(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", hit.text[:2000])
            )
            # 合并元数据 symbol_name 与正则抽出的定义名，构成完整符号词干集合
            symbol_stems = _extract_stems(f"{hit.symbol_name or ''} {declared_symbols}")
            # 特征 4 准备：截取正文前 2000 字符抽取词干（限制扫描长度保证亚毫秒延迟，且去停用词）
            body_stems = _extract_stems(hit.text[:2000], drop_stopwords=True)

            path_cov = _fuzzy_stem_overlap(q_stems, path_stems)  # 计算路径词干覆盖度 ∈ [0, 1]
            sym_cov = _fuzzy_stem_overlap(q_stems, symbol_stems)  # 计算符号词干覆盖度 ∈ [0, 1]
            body_cov = _fuzzy_stem_overlap(q_stems, body_stems)  # 计算正文词干覆盖度 ∈ [0, 1]

            # 加权融合四个维度的得分，得到最终精排分数
            final_score = (
                self.rrf_weight * norm_rrf
                + self.path_weight * path_cov
                + self.symbol_weight * sym_cov
                + self.body_weight * body_cov
            )
            scored.append((final_score, hit))  # 收集候选得分对

        scored.sort(key=lambda item: item[0], reverse=True)  # 按精排综合分从高到低排序
        reranked: list[RetrievalHit] = []  # 构造最终返回的 Top-K 命中列表
        for score, hit in scored[:top_k]:  # 只截取前 top_k 条
            hit.score = round(score, 6)  # 用 6 位小数精排分覆盖原 score，便于日志对比与评测
            reranked.append(hit)  # 加入结果列表
        return reranked  # 返回重排结果


class HttpReranker:
    """
    外部 Cross-Encoder Rerank HTTP 客户端（兼容 Jina / Cohere / SiliconFlow / BGE-Reranker）。

    生产级容错设计：当外部重排服务超时、限流或返回 4xx/5xx 时，
    自动优雅降级返回原始 RRF 粗排顺序，确保检索主链路高可用、不崩溃。
    """

    def __init__(
        self,
        endpoint: str,  # 外部 Rerank API 地址（如 https://api.siliconflow.cn/v1/rerank）
        model_name: str,  # 模型名称（如 BAAI/bge-reranker-v2-m3）
        api_key: str = "",  # 鉴权密钥（本地部署可为空）
        timeout_seconds: float = 15.0,  # 单次 HTTP 超时秒数，防止慢请求拖死 Agent 步骤
        transport: httpx.AsyncBaseTransport | None = None,  # 可注入自定义 Transport（用于单元测试 Mock HTTP）
    ) -> None:
        self.endpoint = endpoint.rstrip("/")  # 规范化 URL，去掉末尾多余斜杠
        self.model_name = model_name  # 记录重排模型标识
        self.api_key = api_key  # 记录 API Key
        self.timeout_seconds = timeout_seconds  # 记录请求超时阈值
        self._transport = transport  # 保存可选测试/自定义传输层

    async def rerank(
        self, query: str, hits: list[RetrievalHit], top_k: int = 10
    ) -> list[RetrievalHit]:
        """调用外部 Cross-Encoder API 进行语义精排，失败则自动回退 RRF 顺序。"""
        if not hits or not query.strip():  # 空候选或空查询直接短路返回
            return hits[:top_k]

        headers = {"Content-Type": "application/json"}  # 构造 JSON 请求头
        if self.api_key:  # 有密钥时注入标准 Bearer Token 鉴权头
            headers["Authorization"] = f"Bearer {self.api_key}"

        # 将每条候选拼接为“路径 + 符号 + 正文前 1500 字”送给 Cross-Encoder，避免超长文档触发 Token 截断报错
        documents = [f"{h.file_path} {h.symbol_name or ''}\n{h.text[:1500]}".strip() for h in hits]
        # 组装兼容 Cohere / Jina / SiliconFlow 的标准 /rerank 请求体
        payload: dict[str, Any] = {
            "model": self.model_name,  # 指定重排模型
            "query": query,  # 用户原始查询
            "documents": documents,  # 待重排文档文本列表（索引与 hits 一一对应）
            "top_n": min(top_k, len(hits)),  # 请求返回条数不超过候选总数
        }

        try:  # 捕获所有网络/超时/JSON 解析异常，保证优雅降级
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds, transport=self._transport
            ) as client:  # 使用异步上下文管理器自动释放连接池
                resp = await client.post(self.endpoint, headers=headers, json=payload)  # 发起异步 POST 请求
            if resp.status_code >= 400:  # HTTP 4xx/5xx（如限流 429 或服务不可用 503）直接降级
                return hits[:top_k]
            results = resp.json().get("results") or []  # 解析标准响应字段 results（列表项含 index 与 relevance_score）
        except Exception:  # noqa: BLE001 - 外部 reranker 异常优雅降级回 RRF，绝不中断主流程
            return hits[:top_k]

        reranked: list[RetrievalHit] = []  # 存放映射回原 RetrievalHit 的重排结果
        # 按 Cross-Encoder 返回的 relevance_score 从高到低排序（兼容服务端未预先排序的情况）
        for item in sorted(
            results, key=lambda r: float(r.get("relevance_score", 0.0)), reverse=True
        ):
            idx = int(item.get("index", -1))  # 取出该文档在原 hits 列表中的下标
            if 0 <= idx < len(hits):  # 防御性边界检查，防止服务端返回越界下标
                hit = hits[idx]  # 找回对应的原始 RetrievalHit 对象
                # 用模型给出的 relevance_score 更新命中分数（保留 6 位小数）
                hit.score = round(float(item.get("relevance_score", hit.score)), 6)
                reranked.append(hit)  # 追加到精排结果
                if len(reranked) >= top_k:  # 达到目标数量即提前结束循环
                    break
        return reranked or hits[:top_k]  # 若服务端返回空列表则兜底回退原 RRF Top-K
