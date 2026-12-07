"""
Playbook 관리 CLI 스크립트

사용 예:
  python scripts/inspect_playbooks.py --list
  python scripts/inspect_playbooks.py --delete pb_123456789abc
  python scripts/inspect_playbooks.py --export-md pb_123456789abc
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.playbook import NavigationPlaybook, playbook_store


def _format_row(pb: NavigationPlaybook) -> str:
    total = pb.success_count + pb.fail_count
    fail_rate = (pb.fail_count / total * 100.0) if total else 0.0
    menu = f" menuId={pb.menu_id}" if pb.menu_id else ""
    return (
        f"{pb.playbook_id} | 성공={pb.success_count} 실패={pb.fail_count} ({fail_rate:.1f}%) "
        f"| {pb.domain}{menu} | {pb.intent_text}"
    )


def _export_markdown(pb: NavigationPlaybook) -> str:
    lines = [f"### {pb.intent_text}", f"- 대상: `{pb.entry_url}`" + (f" (`menuId={pb.menu_id}`)" if pb.menu_id else "")]
    for idx, step in enumerate(pb.steps, 1):
        desc = f"{step.op} ({step.url_path})"
        if step.element_label:
            desc += f" → [{step.element_kind or 'element'}] {step.element_label}"
        lines.append(f"{idx}. {desc}")
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Playbook 조회·삭제·가이드 내보내기")
    parser.add_argument("--list", action="store_true", help="저장된 Playbook 목록 출력")
    parser.add_argument("--delete", metavar="ID", help="지정한 Playbook 삭제")
    parser.add_argument("--export-md", metavar="ID", help="Playbook을 마크다운 가이드 초안으로 출력")
    args = parser.parse_args()

    if args.delete:
        ok = await playbook_store.delete(args.delete)
        print("삭제 완료" if ok else f"찾을 수 없음: {args.delete}")
        return

    items = await playbook_store.list_all()
    if args.export_md:
        target = next((pb for pb in items if pb.playbook_id == args.export_md), None)
        if not target:
            print(f"찾을 수 없음: {args.export_md}", file=sys.stderr)
            sys.exit(1)
        print(_export_markdown(target))
        return

    items.sort(key=lambda x: (-x.success_count, x.fail_count))
    if not items:
        print("(저장된 Playbook이 없습니다)")
        return
    for pb in items:
        print(_format_row(pb))


if __name__ == "__main__":
    asyncio.run(main())
