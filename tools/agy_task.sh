#!/bin/bash
# Claude(설계·검토) → agy(코딩) 위임 실행기. 사용법과 규칙: AGENTS.md 9절.
#   tools/agy_task.sh new  <name> <spec.md>   ../server_go-agy-<name> worktree(브랜치 agy/<name>)를 만들고 명세를 맡긴다
#   tools/agy_task.sh fix  <name> <msg.md>    같은 agy 대화를 이어서 고칠 점(컴파일 오류·검토 의견)을 보낸다
#   tools/agy_task.sh done <name>             (검토자가 worktree에서 커밋한 뒤) 현재 브랜치로 ff 병합하고 worktree를 지운다
# 안전: 항상 --mode accept-edits --sandbox(이 모드에서만 허용 목록이 적용된다 — 모드를 빼면 쓰기 명령도 묻지 않고 실행됨, 실측)
#       + tools/agy_delegate.json(읽기 전용 명령만, 작업 공간 밖 접근 금지). 빌드·테스트·커밋·푸시는 agy가 하지 않는다.
set -euo pipefail
ROOT=$(git rev-parse --show-toplevel)
SETTINGS="${AGY_SETTINGS:-$ROOT/tools/agy_delegate.json}"  # 다른 저장소(so101)에서 쓸 때는 server_go 의 것을 가리킨다
cmd=${1:-}; name=${2:-}
[ -n "$cmd" ] && [ -n "$name" ] || { sed -n 2,5p "$0"; exit 2; }
WT="$(dirname "$ROOT")/$(basename "$ROOT")-agy-$name"

run() {  # run <prompt-file> [extra agy args...]
  local prompt=$1; shift
  local gd; gd=$(git -C "$WT" rev-parse --git-dir)
  (cd "$WT" && agy -p "$(cat "$prompt")" "$@" --settings "$SETTINGS" --mode accept-edits --sandbox \
      --output-format json --print-timeout "${AGY_TIMEOUT:-1200s}" >"$gd/agy_out.json" 2>"$gd/agy_err.log") || true
  python3 - "$gd" <<'EOF'
import json, sys, pathlib
gd = pathlib.Path(sys.argv[1])
try:
    d = json.loads((gd / "agy_out.json").read_text())
except Exception:
    print("agy 출력 없음:", (gd / "agy_err.log").read_text()[-800:]); sys.exit(1)
(gd / "agy_conversation").write_text(d.get("conversation_id", ""))
u = d.get("usage", {})
print(f"[agy] {d.get('status')} {d.get('duration_seconds', 0):.0f}s tokens={u.get('total_tokens')} denied={d.get('denied_actions')}")
print(d.get("response", "") or "(응답 없음 — denied 를 보고 명세나 허용 목록을 고친다)")
EOF
  git -C "$WT" status --short
  git -C "$WT" diff --stat | tail -1
}

case $cmd in
  new)
    spec=$3
    git worktree add -q "$WT" -b "agy/$name"
    # 참고 자료(사진·기록)는 AGY_INPUT 폴더를 worktree 의 _agy_input/ 로 복사 — agy 는 작업 공간 밖을 못 읽는다
    [ -n "${AGY_INPUT:-}" ] && cp -R "$AGY_INPUT" "$WT/_agy_input"
    run "$spec" ;;
  fix)
    conv=$(cat "$(git -C "$WT" rev-parse --git-dir)/agy_conversation")
    run "$3" --conversation "$conv" ;;
  done)
    git merge --ff-only "agy/$name"
    git worktree remove "$WT"
    git branch -d "agy/$name" ;;
  *) sed -n 2,5p "$0"; exit 2 ;;
esac
