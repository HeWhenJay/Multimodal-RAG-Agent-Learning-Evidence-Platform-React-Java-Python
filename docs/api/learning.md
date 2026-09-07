# 学习知识整理 API

学习模块将当前资料索引中的视频片段摘要、字幕和 OCR evidence 整理为可追溯知识点。资料入库不会自动创建复习卡片或 FSRS 状态。

## 工作台流程

```text
RAG READY/PARTIAL
  -> GET /api/learning/materials/{materialId}
  -> 展示摘要、只读原始文字、纠正文、来源渠道和时间范围
  -> 用户选择知识点
  -> POST review-preview（无复习副作用）
  -> 用户编辑并确认
  -> POST /api/learning/review-confirm
  -> 创建或复用 learning_review_card 与 FSRS 初始状态
```

## 接口

- `GET /api/learning/materials/{materialId}`：读取当前索引版本的知识点；首次读取时幂等整理 canonical evidence。
- `PATCH /api/learning/points/{pointId}`：只允许修改摘要、独立纠正文、重点、忽略状态和笔记，不能修改原始文字或 evidence。
- `POST /api/learning/materials/{materialId}/review-preview`：根据所选知识点生成可编辑草稿，不写复习表。
- `POST /api/learning/review-confirm`：重新校验用户、索引版本和服务端 evidence 后，显式加入复习。
- `GET /api/learning/media/{materialId}?ticket=...`：短期签名的视频来源；本地文件使用支持 Range 的响应，OSS 使用公开或临时签名地址。

本地或私有 OSS 视频的 `playbackUrl` 不携带登录令牌。`LEARNING_MEDIA_SIGNING_SECRET` 用于签发一小时有效的播放票据；多实例部署必须配置相同的高熵值，本地单进程未配置时使用进程级随机密钥。
