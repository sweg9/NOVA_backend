# NOVA_backend

하나의 저장소에서 두 가지 실행 모드로 동작하는 sweg9 백엔드입니다(FR-01~FR-12. FR-01, FR-02, FR-08, FR-09의 모델 단계는 `NOVA_AI`를 호출합니다).

2026-11-20 회의 이후 server는 AWS에서, hub는 집에서 실행됩니다.

| 모드 | 실행 방식 | 하는 일 |
|---|---|---|
| `hub` | 집에 있는 노트북에서 `uv run backend hub` (USB 웹캠과 Arduino가 필요합니다) | Reader(로봇이 찍은 사진), Encryption(사진마다 봉인), SQLite 기록, Safety Guard, Streamlit(읽기 전용 화면), 채널 어댑터, RAL을 통한 손 제어 |
| `server` | AWS EC2 인스턴스 1대의 k3s 위 pod | 대시보드의 호출을 hub로, hub의 요청을 enclave로 전달하고, 봉인된 사진을 S3에 저장하며, 모니터링을 맡습니다. 데이터베이스는 없습니다 |

모델(`NOVA_AI`: YOLO11n, Linker, MobileNet)과 자율 정책은 같은 EC2 인스턴스의 Nitro Enclave에서 실행되며, vsock으로 연결됩니다.
- 영상은 집 밖으로 나가지 않습니다. hub는 단계마다 필요한 사진 한 장을 집 밖으로 내보내기 전에 봉인합니다.
- 봉인을 여는 KMS 키는 증명(attestation)된 enclave만 받을 수 있습니다.
- S3에는 사진이 봉인된 상태로 보관됩니다.

두 모드의 운영 로그는 클러스터의 Loki로 모이고 Grafana에서 검색합니다.

설계는 위키에 있습니다: [Stack](https://sweg9.github.io/NOVA_document/overview/stack), [Database](https://sweg9.github.io/NOVA_document/overview/database), [Modules](https://sweg9.github.io/NOVA_document/overview/modules), [Hub messages](https://sweg9.github.io/NOVA_document/api/hub-messages), [NOVA_AI 인터페이스](https://sweg9.github.io/NOVA_document/api/ai-engine).

시스템의 모든 부분은 실행 위치별로 [NOVA](https://github.com/sweg9/NOVA)에도 모여 있습니다: `common/`, `hub/`, `server/`.

## 프로젝트 구조

```text
NOVA_backend/
├── src/backend/
│   ├── cli.py              # `backend <command>`: 모든 모드의 단일 진입점
│   ├── common/             # 모든 모드가 사용: 이름, hub 메시지, 봉인 형식, 실행 기록, 설정, 로그
│   ├── hub/                # hub 모드, 집에서 실행: 기록, orchestrator, Safety Guard, 채널, RAL, Reader
│   │                       #   server, enclave, ai_engine을 import하지 않음
│   ├── server/             # server 모드, AWS에서 실행: API 중계, hub의 WebSocket, S3, enclave 연결
│   │                       #   hub, enclave, ai_engine을 import하지 않음
│   ├── enclave/            # enclave 모드, Nitro Enclave에서 실행: 봉인 해제, ai_engine, 자율 정책
│   │                       #   hub, server를 import하지 않음
│   └── tools/judge.py      # API로 데모 시나리오를 재생하고 안전 규칙을 검사
├── settings/               # hub.yaml, server.yaml, enclave.yaml, risk.yaml: 모든 초기값(C-12), 비밀값 없음(C-10)
├── openapi/                # backend-server.yaml: 이 저장소가 소유한 API 명세, dashboard-proposed.yaml: 요청된 라우트
├── migrations/             # Alembic, hub 데이터베이스용: 테이블은 새 migration으로만 변경
├── firmware/               # 손을 위한 Arduino 스케치(리니어 액추에이터, BTS7960)
├── deploy/                 # k3s 매니페스트, enclave 이미지, AWS 테스트, 개발용 인스턴스
├── scripts/                # demo.sh, demo.ps1: 노트북 한 대에서 전체 데모 실행
├── tests/                  # common, hub, server, enclave, contract, 각각 해당 요구사항 표시(C-01)
├── Dockerfile              # server 이미지
└── skills/                 # harness, git submodule
```

API 명세가 바뀌면 위키의 `public/api/`에 복사합니다. 라우트가 명세와 일치하는지는 테스트가 확인합니다. 비밀값은 환경 변수와 Kubernetes Secret에서만 가져옵니다: `HUB_TOKEN`, `APP_PASSWORD_HASH`(hub), `GRAFANA_ADMIN_PASSWORD`.

## 현황

2026-11-20 분할의 골격입니다([Modules](https://sweg9.github.io/NOVA_document/overview/modules)). 구현 및 테스트 완료:

- **common:** 공유 이름(`vocab.py`), 계약 버전 2의 모든 hub 메시지(`messages.py`), 규칙 L-04, L-05, L-09를 따르는 실행 기록(`runlog.py`), 설정 파일, JSON 로그(`logs.py`).
- **hub:** 데이터베이스 테이블과 migration, 일일 백업, `stub`·`script` 구현을 갖춘 채널 어댑터와 RAL 인터페이스, server 연결(`link.py`: 토큰, 재연결, heartbeat, 정지 우선), 로그인과 세션을 포함해 데이터베이스로 응답하는 명세의 모든 라우트(`app.py`), 설명 템플릿(`explain.py`), `backend seed-demo`(`seed.py`, `demo_home.json`), orchestrator(`orchestrator.py`: 계획, 모든 무선 채널을 순서대로 각 제한 시간 안에 시도, 방문 순서, Safety Guard의 위험 검사, 누를 때마다 그 전에 하는 `refind`와 gate, 불확실할 때 한 번 더 확인, `run_choices`에 남기는 재시도 또는 그대로 두기, 이동 명령, 도착 확인, 비상 정지), 학습 갱신(`learning.py`), 실행 기록(`runs.py`, `backend export-runs`), 스캔과 감시(`scan.py`, `watch.py`, `POST /scans`), 습관과 트리거(`routines.py`, `triggers.py`, `POST /sensors/{sensor}/events`), 채널 테스트를 갖춘 WIFI·IR·BT 어댑터(`channels/`), 시뮬레이터 RAL(`ral/unity_sim.py`), 읽기 전용 Streamlit 화면(`dashboard.py`, `backend dashboard`), 상황, 트리거 소스로서의 데모 시나리오(`scenario.py`, `--demo-scenarios`).
- **server:** hub로 중계되는 명세의 모든 API 라우트(hub가 오프라인이면 `503`), 로그인 횟수 제한, `stop.done`을 기다리는 비상 정지, 그리고 hub의 WebSocket. WebSocket은 hub의 다른 메시지를 막지 않으면서 hub의 요청을 enclave 연결(`server/enclave_link.py`: vsock, 개발 시에는 TCP)로 enclave에 넘기고, 요청에 담긴 봉인된 사진을 그대로 S3에 저장합니다(`server/store.py`, `s3_bucket`).
- **enclave:** enclave 프로그램(`backend enclave`, `enclave/main.py`): 설정과 임시 AWS 자격 증명으로 `init`한 뒤, `ai_engine` 위의 핸들러가 요청마다 하나씩 응답하며, 자율 정책(`decide`, FR-06)을 담당합니다. `FakeEngine`으로 TCP 상에서 테스트했습니다(`tests/contract/test_enclave_link.py`). 아직 Nitro Enclave에서 실행하지는 않았습니다.
- **봉인(C-05):** hub가 사진을 봉인하고(`hub/seal.py`) enclave가 엽니다(`enclave/unseal.py`). 형식은 `common/sealing.py`의 공유 형식을 따릅니다. [봉인된 사진](#봉인된-사진)을 참고하세요.
- **hub 응답:** Reader(`hub/camera.py`)가 단계마다 사진 한 장을 찍어 봉인하고, `hub/answers.py`가 enclave에 결정, 안전 gate(`people`), 카메라 확인을 요청합니다. 응답이나 사진이 없으면 안전한 쪽으로 처리합니다(제안만, 누르지 않음, 불확실). 가짜 KMS와 `FakeEngine`으로 orchestrator부터 enclave의 핸들러까지 테스트했습니다(`tests/contract/test_hub_to_enclave.py`). `refind`는 누르기 전마다 저장된 박스 위치에서 컨트롤을 다시 찾습니다(FR-09). 데모 시나리오(`--demo-scenarios`)는 여전히 고정된 응답을 대신 줍니다. Nitro Enclave 밖에서는 어떤 사진도 열리지 않으므로, Nitro Enclave가 떠 있지 않을 때는 이것이 데모를 진행하는 방법입니다.

`deploy/`의 Dockerfile과 Kubernetes 매니페스트는 아직 실행해 보지 않았습니다.

## 봉인된 사진

2026-11-25 아키텍처: **Hub: Reader → Encryption → (HTTPS) → server → (vsock) → Enclave: Decryption → ML Engine → Policy.** 어떤 사진도 봉인되지 않은 채 집을 떠나지 않으며, 증명된 enclave만 사진을 열 수 있습니다(C-05, 위키: [Hub messages > Sealed photos](https://sweg9.github.io/NOVA_document/api/hub-messages#sealed-photos)). server와 S3는 암호문만 봅니다.

| 단계 | 위치 | 내용 |
|---|---|---|
| 1. 새 데이터 키 | `hub/seal.py` `KmsDataKeys` | `settings/hub.yaml`의 `kms_key_id`로 KMS `GenerateDataKey`(AES_256) 호출: 평문 키와, KMS가 암호화한 같은 키 |
| 2. 암호화 | `hub/seal.py` `seal()` | AES-256-GCM, 무작위 96비트 nonce, 연관 데이터 `nova-seal-v1\|photo_id\|WxH`(`common/sealing.py`). 따라서 다른 id나 크기로 옮겨진 사진은 열리지 않습니다. 평문 키는 버립니다 |
| 3. 전송 | `common/messages.py`의 `Sealed` | `photo_id`, `key`(KMS로 암호화됨), `nonce`, `data`, `w`, `h`, base64. server는 이를 vsock으로 그대로 넘기고 그대로 S3에 저장합니다 |
| 4. 이 enclave만 받는 키 | `enclave/unseal.py` `KmstoolKeys` | AWS의 `kmstool_enclave_cli`와 부모 인스턴스의 vsock 프록시를 거쳐, enclave의 증명 문서로 KMS Decrypt를 호출합니다. 키 정책은 공개된 이미지(PCR)에만 이를 허용합니다 |
| 5. 복호화 | `enclave/unseal.py` `unseal()`, `opener()` | AES-256-GCM이 태그와 연관 데이터를 검사한 뒤, JPEG는 `handlers.py`가 ML Engine에 넘기는 프레임이 됩니다. 밖으로 나가는 것은 응답뿐입니다(A-07) |

**구현 및 테스트 완료**(`tests/contract/test_sealing.py`, "증명된" enclave에만 키를 내주는 가짜 KMS 사용): hub에서 enclave까지의 왕복, 메시지에는 암호문만 담김, 사진마다 새 키와 nonce 사용, 변경·이동·크기 변경된 사진은 열리지 않음, 다른 키나 다른 enclave 이미지로는 열 수 없음, 크기가 열린 사진과 일치해야 함, `kms_key_id`가 없으면 어떤 사진도 집을 떠나지 않음.

**2026-11-26 실제 AWS에서 실행**(`deploy/aws-test/`): `KmsDataKeys`가 실제 KMS 키로 노트북 카메라 사진을 봉인했고, `KmstoolKeys`는 키 정책에 명시된 PCR0를 가진 Nitro Enclave 안에서만 이를 열었습니다. 당시 수행한 단계는 다음과 같습니다.

1. **KMS 키.** 대칭 키를 만들고, 그 id나 별칭을 `settings/hub.yaml`의 `kms_key_id`에 넣습니다. 키 정책은 hub의 IAM 사용자에게 `GenerateDataKey`만 허용하고, `Decrypt`는 공개된 enclave 이미지의 `kms:RecipientAttestation:ImageSha384`(PCR0) 조건이 있을 때만 허용합니다. 정책은 `deploy/README.md`에 적습니다. 정책은 새 enclave 이미지마다 바뀝니다.
2. **hub의 AWS 자격 증명.** 집의 hub를 위한 IAM 사용자(또는 역할)로, 해당 키에 대한 `kms:GenerateDataKey`만 가집니다. 환경 변수에서 가져오며 절대 커밋하지 않습니다(C-10).
3. **Reader**(`hub/camera.py`): 구현 완료. 사진 한 장, 최대 `photo_max_side` px, JPEG, `new_id("ph")`로 만든 `photo_id`, `data_keys(settings)`로 봉인. `SealError`가 나면 해당 단계는 안전한 쪽으로 처리되고 아무것도 전송되지 않습니다.
4. **enclave 이미지.** 프로그램은 구현되어 있습니다(`enclave/main.py`: server가 `init`에서 인스턴스 역할의 임시 자격 증명을 보내고, `build_handlers`가 `settings/enclave.yaml`의 `kms_region`, `kms_proxy_port`, `kmstool_timeout_s`로 `KmstoolKeys`를 만듭니다). 이미지는 `deploy/enclave/Dockerfile`(`/app/kmstool_enclave_cli`의 `kmstool_enclave_cli`, ai-engine, 2 GiB 이하를 유지하기 위한 CPU 전용 torch)이며, `nitro-cli build-enclave`로 빌드합니다. KMS용 `vsock-proxy`는 부모 인스턴스에서 실행됩니다(테스트에서는 systemd로, 전체 경로에서는 `ml-engine` pod에서).
5. **AWS 테스트:** 노트북에서 실제 키로 봉인하고 enclave에서 열기: 2026-11-26 완료. 아직 기록할 것: 부모 인스턴스 자체의 봉인된 키에 대한 `aws kms decrypt`가 거부되는지(키 정책은 증명이 있을 때만 Decrypt를 허용합니다).

### 보안 참고 사항

> **주의.** 봉인은 실제 AWS KMS와 실제 Nitro Enclave에서 한 번 실행되었습니다(2026-11-26, `deploy/aws-test/`). 이 테스트는 TLS를 빼고 진행했기 때문에 봉인된 사진이 평문 HTTP로 전달되었습니다. 사진은 봉인된 상태를 유지했지만 hub 토큰과 세션은 그렇지 않았습니다. 실제 사진에는 TLS를 켜 두세요(전체 경로: `deploy/README.md`).

봉인이 보호하는 것과 보호하지 않는 것:

| | |
|---|---|
| **보호됨** | server, EC2 인스턴스, S3, 네트워크, 그리고 AWS 계정은 있지만 enclave 이미지는 없는 사람에게서 사진 내용을 보호합니다. 이들은 암호문만 보며, KMS는 증명된 이미지에만 데이터 키를 엽니다(C-05) |
| **보호됨** | 바꿔치기나 이동: 봉인된 사진은 자신의 `photo_id`와 크기로만 열리며(GCM 연관 데이터), 한 바이트라도 바뀌면 열리지 않습니다 |
| **보호되지 않음** | hub 자체: hub는 봉인 전 사진을 가지고 있습니다. 탈취된 hub 노트북은 카메라가 보는 것을 봅니다. 업데이트를 유지하고 집 네트워크에서만 사용하세요 |
| **보호되지 않음** | 메타데이터: server는 `photo_id`, 크기, 사진을 보낸 시점, 어떤 단계가 요청했는지를 봅니다. 로그는 사진을 `photo_id`로만 가리킵니다(L-07) |
| **보호되지 않음** | hub 메모리의 평문 데이터 키: Python은 이를 지울 수 없습니다. `seal()`은 즉시 버립니다 |

이 부분을 작업하는 모든 사람이 지켜야 할 규칙:

- **자격 증명을 절대 커밋하지 마세요**(C-10): AWS 키, `HUB_TOKEN`, `APP_PASSWORD_HASH`, 계정 id가 들어간 KMS 키 정책. 이들은 환경 변수나 Kubernetes Secret에서만 가져옵니다. `settings/hub.yaml`의 `kms_key_id`는 id일 뿐 비밀값이 아닙니다.
- `Sealed` 메시지의 `key`, `nonce`, `data`, 평문 데이터 키, 열린 사진을 **절대 로그로 남기거나 출력하지 마세요**. `photo_id`만 로그로 남깁니다.
- **봉인된 사진을 enclave 밖에서 절대 열지 말고**, 학습에도 절대 쓰지 마세요(C-05, 2026-11-24 결정). server나 노트북에서 봉인을 여는 "디버그" 경로는 없으며, 추가해서도 안 됩니다.
- **데이터 키나 nonce를 절대 재사용하지 마세요.** `seal()`은 사진마다 KMS에 새 키를 요청합니다. 이대로 유지하세요.
- **KMS 키 정책은 enclave 이미지를 고정합니다**(`kms:RecipientAttestation:ImageSha384`, PCR0). 새 enclave 이미지가 나오면 이 값이 바뀝니다. 이미지에 맞춰 정책을 갱신하고, 절대 "모든 이미지"로 넓히지 마세요.
- **형식을 바꾸면**(`common/sealing.py`) `FORMAT`(`nova-seal-v1`)도 바꿔서, 이전 enclave가 새 사진을 잘못 읽는 대신 거부하도록 합니다.

**팀이 결정할 사항:** hub가 사진마다 KMS를 호출할지(현재 방식이며 위키에 적힌 대로입니다. 아키텍처 그림에는 아직 Hub → KMS 화살표가 없습니다), 아니면 한 번 받아 둔 KMS 비대칭 공개 키로 봉인해 집의 hub에 AWS 자격 증명이 필요 없게 할지.

## 실행

```bash
uv sync --extra server --extra hub        # Python 3.11
uv run pytest                              # 테스트, import 규칙 포함
uv run ruff check . && uv run ruff format --check .
uv run backend hash-password               # APP_PASSWORD_HASH 값을 출력
```

데모 집 데이터와 함께 server와 hub를 한 머신에서 실행합니다(대시보드 개발용).

```bash
export HUB_TOKEN=dev APP_PASSWORD_HASH='<from hash-password>'
uv run backend seed-demo                   # 한 번만. 처음부터 다시 하려면 data/hub/app.db를 삭제
uv run backend server --port 8000
uv run backend hub --stdout --demo-scenarios --server-url ws://127.0.0.1:8000/ws/hub
```

**명령 하나로 데모 실행.** `scripts/demo.sh up`은 새 데모 집, server, 데모 시나리오를 켠 hub, 대시보드(`../NOVA_frontend/dashboard`, `npm run dev:real`)를 시작합니다. Ctrl-C로 모두 멈춥니다. 다른 터미널에서 `scripts/demo.sh play 1`은 시나리오 1을, `scripts/demo.sh play 3`은 짧은 시나리오 3을 재생하며, 각각 아래와 같이 판정됩니다. 처음 `up`할 때 앱 비밀번호를 묻고 그 해시만 `data/demo.env`에 저장합니다. 로그는 `data/demo/`에 남습니다. `--keep-db`는 기록을 유지하고, `--no-web`은 대시보드를 빼고 실행합니다.

**Windows에서 hub 실행**(데모 노트북이 Windows일 수 있습니다). [uv](https://docs.astral.sh/uv/)와 Node.js를 설치한 뒤 PowerShell에서 실행합니다.

```powershell
uv sync --extra server --extra hub
.\scripts\demo.ps1 up          # -KeepDb, -NoWeb은 위와 같음. 스크립트 실행이 막혀 있으면:
                               # powershell -ExecutionPolicy Bypass -File .\scripts\demo.ps1 up
.\scripts\demo.ps1 play 1      # 두 번째 창에서. 그다음 play 3
```

`demo.sh`와 같은 일을 하며 `data\demo.env`를 함께 사용합니다. Windows에서 `camera_api: auto`는 DirectShow로 카메라를 열며, 노출 고정(FR-08)도 이를 통해 적용됩니다. Windows에서 OpenCV의 기본값(Media Foundation)은 카메라를 느리게 열고 노출 값을 받지 않습니다. Arduino를 쓰려면 `settings/hub.yaml`에 `serial_port`(Arduino IDE에 표시되는 포트, 데모 노트북에서는 `COM6`)를 설정합니다. `demo.ps1`은 아직 Windows에서 실행해 보지 않았습니다. 처음 시도할 때 무언가 멈추면 `data\demo\*.err.log`를 확인하세요.

`--demo-scenarios`를 켜면 `POST /scenarios/new_control/start`(데모 시나리오 1) 또는 `one_press`(시연용 데모 시나리오 3: Wi-Fi로 TV와 히터를 끄고, 조명 하나를 한 번 누름, 약 15초)가 실제 orchestrator를 통해 고정된 응답을 재생합니다. `leave_home`은 모든 실패 경로를 포함한 시나리오 3으로, 대시보드와 테스트용입니다. `/ws/app`에서 지켜볼 수 있습니다. 이 플래그가 없으면 해당 라우트는 404를 응답합니다.

**시나리오 판정기.** server와 hub가 실행 중일 때 `backend judge`는 대시보드처럼 API를 통해 시나리오 1과 짧은 시나리오 3을 재생하고(`--scenario all`은 `leave_home`도 추가), 거주자 역할(질문 승인, 불확실한 실행 한 번 재시도)을 수행한 뒤, 슬라이드용 수치와 함께 통과 또는 실패를 출력합니다: 트리거부터 첫 누름까지, 누름부터 확인 응답까지, 확인 성공률(`src/backend/tools/judge.py`). 또한 모든 실행에서 안전 규칙을 검사합니다: 누르기 직전마다 gate 통과(C-04), 최대 2회 누름(FR-11), 불확실 이후 누르지 않음(FR-08), 무선 우선(C-09).

```bash
JUDGE_PASSWORD=... uv run backend judge --url http://127.0.0.1:8000 --speed 20     # 빠른 확인
JUDGE_PASSWORD=... uv run backend judge --speed 1 --rounds 5 --json judge.json      # 슬라이드용 수치
```

모두 통과하면 종료 코드 0, 검사가 하나라도 실패하면 1입니다. `--speed 1`의 수치만 유효하며, 데모 장비에서는 실제 손 동작 시간이 포함됩니다.

세션 쿠키는 `Secure`, `SameSite=Strict`이므로 대시보드는 개발 서버의 프록시를 거쳐 server를 호출합니다(Vite의 경우 `server.proxy`가 ingress처럼 `/api`를 `http://127.0.0.1:8000`으로 보내고 `/api`를 제거합니다). 브라우저는 `http://localhost`에서 `Secure` 쿠키를 허용합니다.

같은 구성이 AWS의 공용 개발 인스턴스에서도 실행되며, 사용하지 않을 때는 중지해 둡니다: [`deploy/dev-ec2/`](deploy/dev-ec2/README.md).

AWS에서는 `deploy/README.md`에 따라 EC2 인스턴스를 설정한 뒤, 그곳에서 `kubectl apply -k deploy/k8s`를 실행합니다. hub는 집의 노트북에서 실행합니다.

```bash
HUB_TOKEN=... APP_PASSWORD_HASH=... uv run backend hub
```

API와 hub의 WebSocket은 `https://<domain>/api`에, Grafana는 `https://grafana.<domain>`에 있습니다. 도메인은 아직 정해지지 않았습니다.



## 스킬과 표준

`skills/`는 [harness](https://github.com/sweg9/harness) 저장소의 git submodule이며, 팀이 공유하는 표준과 스킬을 담고 있습니다.

```bash
git clone --recurse-submodules <this repo>
git submodule update --init            # 이미 clone한 저장소에서
git submodule update --remote skills   # 최신 스킬로 이동한 뒤 커밋
```
