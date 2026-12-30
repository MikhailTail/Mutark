# Mutark

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](./LICENSE)
[![Stack](https://img.shields.io/badge/stack-Electron%2042%20%2B%20Bun%20%2B%20React%20%2B%20TS-brightgreen)]()
[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6)]()

🌐 [English](./README.md) · [简体中文](./README.zh-CN.md) · [日本語](./README.ja.md) · **한국어**

개발자 및 엔지니어링 자동화를 위해 자체 구축한 데스크톱 AI Agent 워크벤치(**Desktop + CLI + Mobile + IM**)입니다. **멀티 에이전트 / Swarm 시각화 협업, 모바일 원격 모니터링 및 승인, 풀스택 로컬 툴체인**에 집중합니다.

> ⚠️ **활발히 개발 중입니다.** API, 저장 스키마 및 UI가 변경될 수 있습니다. Issue를 통한 피드백과 버그 제보를 환영합니다.

---

## 주요 기능

### 1. 자체 구현 Agent Runtime
- **무거운 프레임워크 비의존**: Agent Loop 상태 머신, 도구 오케스트레이션, 스트리밍 출력, 컨텍스트 윈도우 자동 감지 및 압축을 모두 직접 구현했습니다. 독립 Runtime 프로세스로 동작합니다(개발 모드에서는 Bun으로 TypeScript를 직접 실행, 패키징 버전은 독립 실행 파일 `mutark-runtime.exe`로 컴파일).
- **버전 관리 대화 및 안전한 롤백**: 세션 분기(Fork), 턴별 자동 파일 체크포인트와 호버 원클릭 **여기까지 되돌리기(Undo to Here)**, 스트리밍 채팅 / 검색 가능한 궤적(Trajectory) 듀얼 뷰 전환을 지원합니다.
- **네이티브 웹 검색 및 프록시 지원**: 각 모델 공급자의 네이티브 WebSearch / WebFetch를 우선 호출하며 Windows 시스템 프록시 및 사용자 지정 프록시를 자동 적용합니다.

### 2. Subagents 및 Swarm 하이브 멀티 에이전트 협업
- **Subagents(병렬 서브 에이전트)**: 대화 흐름 내 실시간 상태 카드, 전용 상세 드로어 및 할 일 목록 연동을 제공하며 Git `worktree` 격리, 공유 작업 보드, `TeamPlan` 승인 게이트를 지원합니다.
- **Swarm 모드**: `/swarm` 명령으로 명시적 실행. 픽셀 꿀벌 역할 체계(Coordinator / Worker / Verifier / Monitor / Narrator), `@` 멘션 공유 게시판, 타임라인 리플레이·배속·GIF 내보내기를 지원하는 애니메이션 **Hive / Mentions 그래프**를 제공합니다.

### 3. 멀티 모델 핫스위칭 및 로컬 암호화 저장
- **통합 IR 아키텍처**: 내부적으로 Anthropic Messages 형식을 통합 중간 표현으로 사용하며 Anthropic 네이티브 및 OpenAI 호환 프로토콜을 모두 지원합니다.
- **바로 쓰는 공급자 프리셋**: **Anthropic Claude, DeepSeek, Zhipu GLM, Kimi (Moonshot), Meta Muse(1M 컨텍스트), OpenAI 호환 엔드포인트 및 사용자 지정** 카드 구성을 제공하며, 대화 중에도 모델과 추론 강도를 끊김 없이 전환할 수 있습니다.  
  <sub>참고: 해당 모델 공급자의 API Key를 직접 준비하셔야 합니다. Mutark는 로컬 클라이언트 및 런타임 도구일 뿐 소프트웨어 자체적으로 LLM 서비스를 제공하지 않습니다.</sub>
- **로컬 암호화 영속화**: Electron 호스트에서는 OS 수준 `safeStorage`, Runtime에서는 AES-256-GCM(`~/.mutark/secret.key`, `0600` 권한)으로 암호화 저장하며 JSONL 이벤트 로그 + SQLite 인덱스를 사용합니다.

### 4. MCP, Skills, Plugins 및 데스크톱 자동화
- **`/`와 `@`의 명확한 분리**: `/` 슬래시 명령과 `@` 컨텍스트 참조(워크스페이스 파일 / 스킬 / 협업 멤버)를 구분합니다.
- **MCP 및 플러그인 생태계**: MCP 클라이언트 런타임과 대화 내장 **MCP Apps 인터랙티브 UI**를 완벽 지원하며, 플러그인 카탈로그와 번들 플러그인(`cad-zh`, `wps-office`), Skills / Plugins / `mcp.json` 저장 경로 사용자 지정을 지원합니다.
- **확장 기능**: **Computer Use**(안전 게이트 포함 데스크톱 제어), **Browser Use**(브라우저 자동화), 영속 **Memory**, **Scheduled Tasks**(예약 작업), 로컬 **음성 입력**, **프롬프트 최적화**를 내장합니다.

### 5. 모바일 연결 (동일 Wi-Fi + Cloudflare 원격 접속)
- **듀얼 채널 원격 제어**: **동일 Wi-Fi LAN 직접 연결**과 **Cloudflare 원격 접속**(`cloudflared` 내장, 무설정 Quick Tunnel 및 고정 도메인 Named Tunnel 지원)을 제공합니다.
- **승인 기반 페어링 및 실시간 상태**: 두 채널 모두 **5분 일회성 QR 페어링 + 데스크톱 승인**, 기기별 즉시 권한 철회, 연결된 기기(이름·IP·OS) 실시간 표시를 지원하며 **모바일에는 API Key를 절대 저장하지 않습니다.**
- **모바일 최적화 UX**:
  - 스마트폰 단일 스택 내비게이션(뒤로 가기 제스처 지원) / 태블릿 분할 화면, 라이트 / 다크 / 기기 테마 자동 연동, 플로팅 「최신으로 이동」 버튼;
  - 연결 끊김 시 누락 프레임만 증분 복구하는 재개 가능 WebSocket, 시크릿 모드(iOS Safari 개인정보 보호 브라우징 등) 호환 30초 일회성 `ws-ticket` 인증, 엄지 영역 승인 Dock, 워크스페이스 파일 읽기 전용 미리보기/다운로드.

### 6. IM 플랫폼 연동
- 독립 워커 프로세스로 관리되는 IM 어댑터를 내장하여 **QQ, WeChat, WeCom, DingTalk, Feishu/Lark, Telegram, Slack** 및 **Meta Muse(Bearer 및 OAuth 2.1 PKCE 지원 Remote Streamable HTTP MCP)** 를 지원합니다.
- QR 페어링 / 6자리 페어링 코드 승인, 스트리밍 응답, 작업 디렉터리 경계 내 이미지 첨부, 원격 도구 승인 인터랙션을 지원합니다.

### 7. 내장 PTY 터미널 및 `mutark` / `mtk` CLI
- **내장 호스트 터미널**: `node-pty` + `xterm.js` 기반으로 하단 / 우측 도킹 원클릭 전환, 멀티 탭, PowerShell 7 / Windows PowerShell / CMD / Git Bash 실행 설정을 제공합니다.
- **CLI(`mutark` / 짧은 별칭 `mtk`)**: 데스크톱과 공급자·세션·Skills·Plugins·MCP 설정을 공유하며, 대화형 REPL, 파이프 기반 `-p` 비대화형 모드(`text` / `json` / `stream-json`), `-c` / `-r` 세션 이어하기, 설정 화면 및 Windows 설치 마법사에서의 원클릭 `PATH` 등록을 지원합니다.

### 8. 로컬 보안, 세분화된 권한 및 원클릭 진단
- **세분화된 권한 거버넌스**: 영속 `allow` / `ask` / `deny` 규칙 엔진(`~/.mutark/permission-rules.json`, 데스크톱 전용 수정), 부작용 없는 읽기 전용 Bash 명령 자동 승인, 명령 접두사별 허용 기억(예: `Bash(bun test:*)`), 민감 경로 강력 보호(`~/.mutark/secret.key`, `~/.ssh`, `.git/hooks` 등), PowerShell / Bash 심층 위험 분석 및 자식 프로세스 AI/검색 API Key 환경 변수 제거를 제공합니다.
- **진단 및 Doctor**: 설정 내 진단 센터와 `mutark doctor` 명령으로 실행 환경, Runtime 상태, 모델 연결, 프록시, Shell/PATH 점검 및 마스킹된 진단 보고서 내보내기를 지원합니다.

---

## 기술 스택 및 아키텍처

**Electron 42 + Bun + React 19 + TypeScript + Zustand + Vite**

- **Electron 메인 프로세스(`electron/`)**: 창/트레이 수명 주기, `safeStorage` 키 보관, `node-pty` 터미널, `cloudflared` 터널 상태 머신 및 로컬 프록시 브리지, CLI `PATH` Shim 관리.
- **독립 Agent Runtime(`src/runtime/`)**: `Bun.serve` 기반 로컬 HTTP/WS 게이트웨이, 제한된 LAN/원격 모바일 게이트웨이, IM 슈퍼바이저 및 암호화 저장소 제공.
- **React UI(`desktop/src/`)**: 단일 빌드 산출물로 Electron 데스크톱 UI와 모바일/태블릿 H5 UI를 모두 구동합니다.

### 디렉터리 구조

각 디렉터리를 클릭하면 해당 모듈의 상세 하위 구조를 확인할 수 있습니다:

| 디렉터리 | 설명 |
|---|---|
| [`src/runtime/`](./src/runtime/) | 독립 Agent Runtime(Agent Loop, 도구, 권한, MCP, Swarm, IM, 게이트웨이, 영속 저장) |
| [`src/cli/`](./src/cli/) | Mutark CLI 소스(대화형 REPL, `-p` 출력 모드, 세션 브리지, 관리 서브커맨드) |
| [`desktop/src/`](./desktop/src/) | React 프런트엔드(데스크톱 앱 및 모바일/태블릿 H5 공통 빌드) |
| [`electron/`](./electron/) | Electron 메인 프로세스 및 프리로드(창, 키 관리, PTY 터미널, Cloudflare 터널, CLI Shim) |
| [`builtin-plugins/`](./builtin-plugins/) | 번들 내장 플러그인(`cad-zh`, `wps-office`) |
| [`bin/`](./bin/) | CLI 진입 래퍼(`mutark` / `mtk`) |
| [`tests/`](./tests/) | 단위 및 통합 테스트 스위트(Mock 모델 사용, API 비용 없음) |

---

## 설치 및 실행

### 요구 사항
- **Bun** (Runtime 실행, 테스트 및 빌드에 권장)
- **Node.js ≥ 20**
- **Windows x64** (현재 주요 대상 및 설치 파일 빌드 플랫폼)

### 개발 및 테스트

```bash
# 1. 루트 및 프런트엔드 의존성 설치
bun install
cd desktop && bun install && cd ..

# 2. 타입 검사 (루트 + 프런트엔드)
bun run typecheck

# 3. 전체 테스트 실행
bun test

# 4. 데스크톱 앱 빌드 및 실행 (개발 모드: Runtime이 TS를 직접 실행)
bun run start
```

> 프런트엔드 코드 수정 후에는 `bun run build:desktop` 실행 뒤 앱을 재시작하세요. Electron 메인 프로세스 수정 후에는 `bun run build:electron`을 실행하세요.

### Windows 설치 파일 빌드

```bash
bun run dist:win
```

내장 `cloudflared` 준비, 아이콘 생성, Electron/프런트엔드 빌드, 독립 `mutark-runtime.exe` 컴파일 및 NSIS 설치 파일 빌드를 일괄 수행하여 `release/Mutark Setup 0.1.0.exe`를 생성합니다.

---

## CLI 빠른 시작

데스크톱 **설정 → 터미널 및 CLI**에서 사용자 `PATH`에 추가하거나 Windows 설치 마법사에서 `PATH` 옵션을 선택하면 어느 터미널에서나 `mutark` 또는 짧은 별칭 `mtk`를 사용할 수 있습니다:

```bash
# 현재 디렉터리에서 대화형 세션 시작 (데스크톱과 설정·기록 공유)
mutark
mtk "현재 저장소의 모듈 의존성을 분석해 줘"

# 현재 디렉터리 최근 세션 이어하기 / 기록에서 선택해 복원
mutark -c
mutark -r

# 비대화형 단발 실행 및 파이프 코드 리뷰
mutark -p "최근 git 커밋을 요약해 줘"
git diff | mtk -p "이 변경 사항을 리뷰하고 잠재적 위험을 알려 줘"
mutark -p --output-format json "핵심 진입 파일 목록을 출력해 줘"

# 관리 서브커맨드
mutark sessions list          # 공유 세션 목록
mutark providers              # 동기화된 공급자 및 모델 목록
mutark mcp list               # 구성된 MCP 서버 목록
mutark doctor --probe         # 환경 및 모델 연결 진단
```

---

## 모델 공급자 설정

최초 실행 시 **설정 → 모델 및 공급자**로 이동합니다:

1. **「＋ 모델 추가」**를 클릭해 프리셋(Claude / DeepSeek / Zhipu GLM / Kimi / Meta Muse / OpenAI 호환)을 선택하거나 사용자 지정 Base URL, API Key, 모델을 입력합니다;  
   <sub>참고: API Key는 직접 준비해야 하며 소프트웨어 자체적으로 LLM 서비스를 제공하지 않습니다.</sub>
2. 카드의 **「테스트」** 버튼으로 연결을 확인한 뒤 기본 모델로 지정합니다;
3. 컨텍스트 윈도우는 자동 감지 및 프리셋 폴백으로 관리됩니다.

> 모든 API Key는 로컬 기기에 암호화되어 저장되며(Electron `safeStorage` + `~/.mutark/secret.key` AES-256-GCM), 모바일 및 IM 측에는 키가 제거된 공급자 메타데이터만 전달됩니다.

---

## Runtime 단독 실행 (디버그)

```bash
MUTARK_PORT=39999 bun run src/runtime/server/index.ts
# GET  /health
# POST /api/sessions   { cwd, provider: { providerId, apiFormat, apiKey, defaultModel } }
# WS   /ws/:sessionId?lastSeq=N
# MUTARK_TOKEN 설정 시 /health 외 모든 엔드포인트에
# Authorization: Bearer <token> (또는 mutark_token cookie / ?token=) 필요
```

---

## 개발 현황

- [x] 자체 Agent Runtime, 도구 오케스트레이션, 권한 승인, 컨텍스트 압축, 턴별 파일 롤백(Undo to Here)
- [x] 멀티 모델 핫스위칭, 네이티브 WebSearch / WebFetch, 시스템 프록시 및 로컬 키 암호화
- [x] 인라인 Subagents 카드/드로어 + 픽셀 꿀벌 Swarm 그래프(리플레이 · 배속 · GIF 내보내기)
- [x] MCP 런타임, MCP Apps 인터랙티브 UI, Skills / Plugins 및 번들 플러그인
- [x] 모바일 연결(LAN Wi-Fi + Cloudflare 원격 접속, 페어링 승인, 재개 가능 WS, 시크릿 모드 `ws-ticket`, 라이트/다크 자동 테마)
- [x] IM 플랫폼 연동(QQ / WeChat / WeCom / DingTalk / Feishu / Telegram / Slack / Meta Muse)
- [x] 내장 PTY 터미널(하단/우측 도킹) 및 `mutark` / `mtk` CLI
- [x] 세분화된 영속 권한 규칙(`allow` / `ask` / `deny`), 민감 경로 보호, PowerShell/Bash 심층 분석 및 자식 프로세스 환경 변수 제거
- [x] 진단 센터(Diagnostics & Doctor), 예약 작업, 영속 메모리, 음성 입력, Computer Use & Browser Use
- [ ] **예정**: 토큰 비용 통계 패널, macOS / Linux 설치 파일

## 참고 사항

1. **보안 경계 (OS 수준 샌드박스 격리 미지원)**: Mutark는 민감 경로 강력 보호(`~/.mutark/secret.key`, `~/.ssh`, `.git/hooks` 등), PowerShell/Bash 심층 위험 분석, 자식 프로세스 환경 변수 제거, 세분화된 권한 규칙을 통한 로컬 애플리케이션 수준 방어를 제공하며, AppContainer나 컨테이너 같은 OS 수준 샌드박스 격리는 **제공하지 않으며 향후에도 내장하지 않습니다**. 신뢰할 수 없는 코드를 강하게 격리해야 하는 경우 외부 컨테이너나 가상 머신에서 실행하시기 바랍니다.
2. **TeamPlan 실행**: 계획 제출 → 사용자 승인 → 실행을 지원하며, 세부 하위 작업 분배는 승인된 계획에 따라 코디네이터가 자율적으로 진행합니다.

## 라이선스

[MIT](./LICENSE) © 2026 MikhailTail
