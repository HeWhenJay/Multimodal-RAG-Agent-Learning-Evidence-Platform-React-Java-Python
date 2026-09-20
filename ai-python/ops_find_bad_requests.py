"""可观测性运维脚本：在若干条请求中找出"错误的那条"。

这是 KP-01 最后一个产出物 —— 回答"如何在海量请求中定位问题请求"。

运行：
    cd /Users/whenjay/Documents/ChatGPT/study/ai-python
    LANGFUSE_KEY_FILE=/Users/whenjay/Desktop/LangFusekey.txt \
      ../.venv/bin/python ops_find_bad_requests.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rag.observability.langfuse_tracing import get_langfuse  # noqa: E402


def show(title: str) -> None:
    print()
    print("=" * 70)
    print(title)
    print("=" * 70)


def main() -> None:
    client = get_langfuse()
    if client is None:
        print("Langfuse 未启用")
        return

    # ------------------------------------------------------------------
    # 方法 1：按 score 过滤 —— 最精准，直接命中"业务上不对劲"的请求
    # ------------------------------------------------------------------
    show("方法 1：按 score 找可疑请求")
    for name, desc in [
        ("refusal", "拒答（≈检索没召回）"),
        ("weak_evidence", "证据偏弱（答了但依据不牢）"),
        ("answer_status", "回答状态分布"),
    ]:
        try:
            found = client.api.scores_v3.get_many_v3(name=name, limit=20, fields="subject")
            print(f"\n  【{name}】{desc}")
            if not found.data:
                print("     （无数据）")
            for item in found.data:
                subject = getattr(item, "subject", None)
                trace_id = getattr(subject, "id", None) if subject else None
                print(
                    f"     value={str(item.value):10s} "
                    f"trace={str(trace_id)[:16]}  {item.comment or ''}"
                )
        except Exception as exc:
            print(f"  【{name}】查询失败：{str(exc)[:120]}")

    # ------------------------------------------------------------------
    # 方法 2：按 level 过滤 —— 找程序层面的错误/告警
    # ------------------------------------------------------------------
    show("方法 2：按 level 找报错 span")
    import datetime as dt

    now = dt.datetime.now(dt.timezone.utc)
    frm = now - dt.timedelta(hours=24)
    for level in ("ERROR", "WARNING"):
        try:
            res = client.api.observations.get_many(
                from_start_time=frm,
                to_start_time=now,
                level=level,
                limit=10,
                fields="core,basic",
            )
            print(f"\n  【{level}】共 {len(res.data)} 条")
            for item in res.data:
                print(
                    f"     {item.name}  trace={str(item.trace_id)[:16]}  "
                    f"{item.status_message or ''}"
                )
        except Exception as exc:
            print(f"  【{level}】查询失败：{str(exc)[:120]}")

    # ------------------------------------------------------------------
    # 方法 3：按置信度排序 —— 找"最不确定"的请求
    # ------------------------------------------------------------------
    show("方法 3：按置信度找最不确定的请求")
    try:
        found = client.api.scores_v3.get_many_v3(name="confidence", limit=50, fields="subject")
        items = [i for i in found.data if isinstance(i.value, (int, float))]
        items.sort(key=lambda i: i.value)
        print(f"\n  共 {len(items)} 条，置信度最低的 5 条：")
        for item in items[:5]:
            subject = getattr(item, "subject", None)
            trace_id = getattr(subject, "id", None) if subject else None
            print(f"     confidence={item.value:.4f}  trace={str(trace_id)[:16]}")
    except Exception as exc:
        print(f"  查询失败：{str(exc)[:150]}")

    print()
    print("=" * 70)
    print("拿到 trace_id 后，进 UI 查看：")
    print(f"  {os.getenv('LANGFUSE_HOST')}/project/<projectId>/traces/<trace_id>")
    print("=" * 70)


if __name__ == "__main__":
    main()
