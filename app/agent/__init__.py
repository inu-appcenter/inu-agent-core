"""
Agent Task Runtime

서버가 소유하는 멀티턴 작업(Task) 단위로 에이전트를 실행합니다.
- 대화 전체(도구 결과 포함), 계획(plan), 대기 중인 인터럽트(되묻기/승인/단말기 액션)를 저장
- ask_user / request_confirmation / 클라이언트 액션 결과가 모두 같은 resume 경로로 재개
"""
