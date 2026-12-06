"""文科语料向量检索工具链。

模块：
    config   配置与常量
    cf       Cloudflare Workers AI 客户端（文本/图片/视频/音频）
    store    向量库 schema 与读写
    sources  从发布包枚举待嵌入单元
    build    增量构建
    search   FTS5 + 向量 + RRF
    eval     Recall@k / MRR / nDCG@10
    cli      命令行
"""

__version__ = "0.1.0"
