"""爱莉希雅 Python 实现入口。

用法：
    python main.py                 # 交互式对话
    python main.py demo            # 运行完整演示流程
    python main.py sleep           # 执行一次睡眠/梦境周期
    python main.py status          # 查看主体状态
    python main.py audit           # 校验黑匣哈希链并输出脱敏摘要
"""
from __future__ import annotations

import json
import sys
from typing import Any

from config.settings import Settings, load_settings
from core.system_coordinator import SystemCoordinator, build_system
from interaction.conversation_manager import TextInterface


def pretty(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def build(settings: Settings | None = None) -> SystemCoordinator:
    return build_system(settings or load_settings())


def _print_chat(result: dict[str, Any], ui: TextInterface) -> None:
    print(ui.render(result))
    if result.get("memories_written"):
        print(f"[本次写入记忆 {len(result['memories_written'])} 条]")
    for note in result.get("notes", []):
        print(f"[提示] {note}")


def interactive(coordinator: SystemCoordinator) -> None:
    ui = TextInterface(coordinator.settings.subject_name)
    print("=" * 64)
    print(f"{coordinator.settings.subject_name} 已启动。输入 /help 查看命令，/quit 退出。")
    print("=" * 64)
    while True:
        try:
            line = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line in {"/quit", "/exit"}:
            break
        try:
            handle_command(coordinator, line)
        except Exception as exc:  # 交互命令错误不应终止主体进程
            print(f"[错误] {exc}")
    coordinator.shutdown()
    print("主体已安全停止。")


def handle_command(coordinator: SystemCoordinator, line: str) -> None:
    elysia = coordinator.elysia
    parts = line.split()
    command = parts[0]
    if command == "/help":
        print(
            "/status | /sleep [分钟] | /wake | /dreams | /dream <id> | "
            "/decide-dream <id> <full|partial|temporary|defer|none|forget>\n"
            "/echo <小时> | /mem <关键词> | /forget <id> [原因] | "
            "/audit | /goals | /goal <标题> | /go <goal_id>\n"
            "/personality | /evolve <L2|L3> <键> <增量> <原因> | /pending | "
            "/approve <change_id> <yes|no> | /specific-dream <描述> | "
            "/fault <F1-F4> | /recover | /quit\n"
            "/research-topic <公开主题> | /research | /research-notes"
        )
    elif command == "/status":
        print(pretty(elysia.status()))
    elif command == "/sleep":
        minutes = int(parts[1]) if len(parts) > 1 else None
        print(pretty(elysia.sleep_now(minutes, force=True)))
    elif command == "/wake":
        print(pretty(elysia.wake()))
    elif command == "/dreams":
        print(pretty(elysia.dreams()))
    elif command == "/dream":
        dream = elysia.sleep.get_dream(parts[1])
        print(pretty(dream or {"error": "梦境不存在、已消退或超出当前读取权限"}))
    elif command == "/decide-dream":
        if elysia.sleep.get_dream(parts[1]) is None:
            print(pretty({"error": "梦境不存在、已消退或超出当前读取权限"}))
        else:
            decision = elysia.decide_dream(parts[1], parts[2])
            memory = decision.pop("memory", None)
            if memory:
                decision["memory_id"] = memory["id"]
            print(pretty(decision))
    elif command == "/echo":
        print(pretty(elysia.decay_dream_echoes(float(parts[1]))))
    elif command == "/mem":
        print(pretty(elysia.memory_search(" ".join(parts[1:]), limit=10)))
    elif command == "/forget":
        memory_id = parts[1]
        reason = " ".join(parts[2:]) or "用户提出删除申请"
        print(pretty(elysia.request_memory_deletion(memory_id, reason)))
    elif command == "/audit":
        print(pretty(elysia.verify_blackbox()))
        print(pretty(elysia.audit_summary()))
    elif command == "/goals":
        print(pretty(elysia.goals.list()))
    elif command == "/goal":
        print(pretty(elysia.create_goal(" ".join(parts[1:]))))
    elif command == "/go":
        print(pretty(elysia.execute_goal(parts[1])))
    elif command == "/research-topic":
        print(pretty(elysia.suggest_public_research(" ".join(parts[1:]))))
    elif command == "/research":
        print(pretty(elysia.research_cycle()))
    elif command == "/research-notes":
        print(pretty(elysia.web_research_notes()))
    elif command == "/personality":
        print(pretty(elysia.personality.snapshot()))
    elif command == "/evolve":
        layer, key, delta, reason = parts[1], parts[2], float(parts[3]), " ".join(parts[4:])
        print(pretty(elysia.propose_personality_change(layer, key, delta, reason)))
    elif command == "/pending":
        print(pretty(elysia.personality.pending_changes()))
    elif command == "/approve":
        approved = parts[2].lower() in {"yes", "y", "true", "1"}
        print(pretty({"approved": elysia.approve_personality_change(parts[1], approved)}))
    elif command == "/specific-dream":
        print(pretty(elysia.request_specific_dream(" ".join(parts[1:]))))
    elif command == "/fault":
        print(pretty(elysia.runtime_fault(parts[1], "手动演示故障")))
    elif command == "/recover":
        print(pretty(elysia.recover_runtime()))
    else:
        result = coordinator.conversation.handle_input(line)
        _print_chat(result, TextInterface(coordinator.settings.subject_name))


def run_demo(coordinator: SystemCoordinator) -> None:
    elysia = coordinator.elysia
    ui = TextInterface(coordinator.settings.subject_name)

    def section(title: str) -> None:
        print("\n" + "=" * 72)
        print(title)
        print("=" * 72)

    section("1. 主体启动与完整性基线")
    print(pretty(elysia.startup()))

    section("2. 对话：人格、情绪、证据与来源")
    for message in [
        "你好，我叫凛。我喜欢在雨天读书，也不太喜欢吵闹的环境。",
        "请记住：我对花粉过敏。",
        "今天有点累，但和你聊天让我放松了一些。",
    ]:
        result = coordinator.conversation.handle_input(message)
        _print_chat(result, ui)

    section("3. 记忆检索与来源标记")
    found = elysia.memory_search("雨天 花粉", limit=5)
    print(pretty(found))
    target_ids = [item["id"] for item in found if not item["protected"]][:2]

    section("4. MSM 记忆访问：用户 / 外部 AI")
    if target_ids:
        print("[用户申请 A2 内容级访问]")
        print(pretty(elysia.request_memory_access(
            "用户凛", target_ids, requester_kind="user",
            purpose="查看刚才提到的偏好", requested_level="A2",
        )))
        print("[外部 AI 申请 A2 访问 -> 应被限制为摘要级或拒绝]")
        print(pretty(elysia.request_memory_access(
            "外部AI-X", target_ids, requester_kind="ai",
            purpose="跨 AI 记忆共享", requested_level="A2",
        )))
        print("[删除申请 -> 只登记，不直接删除]")
        request = elysia.request_memory_deletion(target_ids[-1], "用户希望删除这条记忆")
        print(pretty(request))
        print("[爱莉希雅自主决定暂缓删除]")
        print(pretty(elysia.decide_memory_deletion(target_ids[-1], "defer", "需要确认是否真的不再需要")))
    else:
        print("没有找到可演示的表层记忆。")

    section("5. 自主目标：形成、执行与经验写入")
    goal = elysia.create_goal(
        "了解雨天阅读的舒适环境", "整理光照、声音与空间因素。",
        kind="temporary", value_score=0.6, risk_score=0.2,
    )
    print(pretty(goal))
    print(pretty(elysia.execute_goal(goal["goal_id"])))

    section("6. 睡眠与梦境：多模态模拟、隐私与自主保留")
    sleep_result: dict[str, Any] = {}
    for _ in range(3):
        sleep_result = elysia.sleep_now(60, force=True)
        if sleep_result.get("dreams"):
            break
    print(pretty(sleep_result))
    dreams = elysia.dreams(limit=3)
    if dreams:
        dream = dreams[0]
        print("[梦境元数据，不展示受隐私保护的场景细节]")
        print(pretty({
            "dream_id": dream["dream_id"],
            "nature": dream["nature"],
            "privacy_level": dream["privacy_level"],
            "summary": dream["summary"],
            "source_tags": dream["source_tags"],
        }))
        print("[爱莉希雅自主决定：部分保留特殊梦境]")
        print(pretty(elysia.decide_dream(dream["dream_id"], "partial", "这段梦境有个人意义，但不完整保留")))
        print("[尝试指定梦境 -> 不支持]")
        print(pretty(elysia.request_specific_dream("我想梦到海边")))
    else:
        print("本次演示未生成梦境；按说明书，梦境可以随机不发生。")

    section("7. 梦境回声自然衰减与普通梦境清理")
    print(pretty(elysia.decay_dream_echoes(24.0)))

    section("8. 同步冲突：一致性优先，暂停重要写入")
    first = coordinator.runtime.sync.submit("conversation_state", "device-A", 1, "状态A")
    print(pretty(first))
    conflict = coordinator.runtime.sync.submit(
        "conversation_state", "device-B", 1, "状态B", base_version=0
    )
    print(pretty(conflict))
    print(f"important_writes_paused = {coordinator.subject.state.important_writes_paused}")
    if conflict.get("status") == "conflict":
        print(pretty(coordinator.runtime.sync.resolve(
            conflict["conflict_group"], conflict["sync_id"]
        )))

    section("9. 技术故障与恢复：睡眠状态不被改写")
    print(pretty(elysia.runtime_fault("F4", "模拟进程中断")))
    print(pretty(elysia.recover_runtime()))

    section("10. AIS 完整性、黑匣哈希链与脱敏审计")
    print(pretty(elysia.ais.verify()))
    print(pretty(elysia.verify_blackbox()))
    print(pretty(elysia.audit_summary()))
    coordinator.shutdown()
    print("\n演示结束。")


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else "chat"
    settings = load_settings()
    coordinator = build(settings)
    try:
        if command == "demo":
            run_demo(coordinator)
        elif command == "sleep":
            minutes = int(sys.argv[2]) if len(sys.argv) > 2 else None
            print(pretty(coordinator.elysia.sleep_now(minutes, force=True)))
            coordinator.shutdown()
        elif command == "status":
            print(pretty(coordinator.status()))
            coordinator.shutdown()
        elif command == "audit":
            print(pretty(coordinator.elysia.verify_blackbox()))
            print(pretty(coordinator.elysia.audit_summary()))
            coordinator.shutdown()
        else:
            interactive(coordinator)
    finally:
        # 正常路径已关闭；异常路径避免重复关闭。
        try:
            coordinator.db.close()
        except Exception:
            pass


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
