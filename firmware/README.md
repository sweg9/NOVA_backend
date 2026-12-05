# 펌웨어

손을 위한 Arduino 스케치입니다. 집 노트북의 hub는 USB 시리얼로 보드와 통신합니다(`settings/hub.yaml`의 `serial_port`, `hand: linear_actuators`와 함께). server 이미지에는 포함되지 않습니다: `Dockerfile`은 `src/`와 `settings/server.yaml`만 복사합니다.

| 스케치 | 하는 일 |
|---|---|
| `actuator/actuator.ino` | 손: hub가 보내는 아래 시리얼 명령을 읽습니다(`hand: linear_actuators`) |
| `bench/bench.ino` | 벤치 테스트: 리니어 액추에이터 하나를 20 mm 내밀었다가 되돌리기를 양 끝에서 1초씩 쉬며(왕복 약 7초) 무한 반복합니다. 명령은 읽지 않습니다 |

## 보드

- Arduino Uno급 AVR 보드(`arduino:avr` 코어). 5번과 6번 핀은 PWM 핀이어야 합니다.
- 보드와 리니어 액추에이터 사이에 별도 모터 전원을 쓰는 BTS7960 모터 드라이버를 둡니다. 보드와 드라이버의 그라운드를 연결합니다.
- 업로드: Arduino IDE에서 `actuator/actuator.ino`(또는 `bench/bench.ino`)를 열고(스케치는 같은 이름의 폴더 안에 있어야 합니다), 보드와 포트를 선택한 뒤 업로드합니다.

## 핀 배선

| Arduino 핀 | BTS7960 | 역할 |
|---|---|---|
| 5 (PWM) | `RPWM` | A1 내밀기(전진), 최대 duty |
| 6 (PWM) | `LPWM` | A1 되돌리기, 최대 duty |
| 7 | `R_EN` | A1 enable, high 유지 |
| 8 | `L_EN` | A1 enable, high 유지 |
| 9, 10, 11, 12 | 두 번째 BTS7960 | A2, 같은 순서로 같은 역할. 벤치에는 아직 배선하지 않음 |
| `LED_BUILTIN` | 없음 | 액추에이터가 움직이는 동안 켜짐 |

- 이동 거리는 측정이 아니라 시간으로 정합니다. `bench.ino`에서 `moveMm`은 모터를 최대 duty로 `mm / SPEED_MM_S`초 동안 돌립니다. `SPEED_MM_S`(8 mm/s)는 추정값입니다. `actuator.ino`에서는 hub가 미는 시간을 ms로 줍니다(`src/backend/hub/orchestrator.py`의 `PUSH_MS`, 2000 ms, 보드의 상한. 2026-11-26 벤치에 멀티탭이 없어 멀티탭에서는 아직 측정하지 못했으므로, 이 시간 안에 스위치가 눌리도록 장착 거리를 맞춥니다. 그다음 `RELEASE` 전까지 `HOLD_S`, 2초 동안 내민 상태를 유지합니다). 되돌리기는 미는 시간의 1.2배에 100 ms를 더한 만큼 돌려서, 액추에이터가 항상 끝 스위치에 닿고 위치가 어긋나지 않게 합니다.
- 방향 핀은 한 번에 하나만 구동하며, 다른 하나는 먼저 0으로 설정합니다.

## 시리얼 명령 형식

양쪽 모두 구현되어 있습니다: `actuator/actuator.ino`와 `src/backend/hub/ral/linear_actuators.py`(RAL: `press`, `release`, `stop`, `src/backend/hub/ral/base.py`). 테스트: 스케치처럼 응답하는 가짜 보드를 쓰는 `tests/hub/test_linear_actuators.py`.

- 115200 baud, 8N1. 한 줄에 명령 하나, ASCII, `\n`으로 끝납니다. 보드는 명령마다 한 줄로 응답합니다. 시작할 때 `READY`를 출력합니다(Uno는 포트가 열릴 때 재시작하므로 hub는 2초 기다립니다).
- 응답에 명령과 액추에이터 이름이 들어 있으므로, `PRESS`가 아직 응답을 기다리는 중에도 `STOP`이 처리될 수 있습니다: `OK <command> [<actuator>]` 또는 `ERR <command> [<actuator>] <reason>`.

| 명령 | RAL 호출 | 보드 동작 | 응답 |
|---|---|---|---|
| `PRESS <actuator> <push_ms>` | `press(actuator, push_ms)` | `push_ms`(1~2000) 동안 내민 뒤 유지 | 밀기가 끝나면 `OK PRESS A1` |
| `RELEASE <actuator>` | `release(actuator)` | 시작 위치로 되돌림 | 돌아오면 `OK RELEASE A1` |
| `STOP` | `stop()` | 이동 중이어도 모든 모터를 즉시 끔(FR-10) | 끊긴 이동에 대해 `ERR PRESS A1 stopped`, 그다음 `OK STOP` |
| `RESET` | `reset()`, 그다음 `press` | 모든 액추에이터를 끝까지 되돌린 뒤 다시 `PRESS`를 받음 | 다 돌아오면 `OK RESET` |
| `PING` | 없음 | 아무것도 하지 않음 | `OK PING`, `STOP` 이후에는 `OK PING stopped` |

| `ERR` 사유 | 발생 시점 |
|---|---|
| `stopped` | `STOP` 이후 `RESET` 전에 `PRESS`나 `RELEASE`를 보냄(C-04) |
| `busy` | 해당 액추에이터가 아직 움직이는 중이거나, `RESET`이 모두 되돌리는 중 |
| `bad_ms` | `push_ms`가 없거나 1~2000 범위를 벗어남 |
| `not_back` | 액추에이터가 아직 나와 있는데 `PRESS`를 보냄: 먼저 `RELEASE` |
| `unknown_actuator`, `unknown_command` | 액추에이터가 없으면 `?`로, 명령을 알 수 없으면 명령을 `?`로 표기 |

hub나 USB 연결이 죽어도 손이 멈추도록 보드 자체에 안전장치가 있습니다(C-04, 위키 Stack).

- 밀기는 최대 2000 ms로 제한됩니다(`MAX_PUSH_MS`).
- `RELEASE` 없이 5초(`HOLD_MAX_MS`) 동안 나와 있는 액추에이터는 스스로 되돌아가며 `EVT RELEASE A1 hold_timeout`을 출력합니다.
- `STOP` 이후에는 `RESET` 전까지 아무것도 움직이지 않습니다. hub는 정지 후 거주자가 새로운 동작을 시작할 때만(orchestrator가 `reset()`을 호출), 안전 gate를 통과한 누름 직전에 `RESET`을 보냅니다. Arduino의 리셋 버튼을 눌러도 움직임 없이 정지 상태가 해제됩니다.

## 수동 조작

`backend hand`는 hub 없이 보드와 통신합니다(hub가 포트를 점유하므로 먼저 hub를 멈춥니다). `settings/hub.yaml`의 `serial_port`와 `actuators`, 또는 `--port`를 읽습니다.

```sh
uv run backend hand ping
uv run backend hand press A1               # hub와 같게: 2000 ms 밀기(PUSH_MS), 스위치 위에서 2초(HOLD_S), 되돌리기
uv run backend hand press A1 --ms 1500 --hold-s 1   # 다른 시간으로, 패널에서 조정할 때
uv run backend hand press A1 --hold        # 누르고 내민 상태 유지(5초 후 스스로 되돌아감)
uv run backend hand release A1
uv run backend hand stop
uv run backend hand reset                  # 정지 후: 모두 되돌리고 다시 PRESS를 받음
```

`backend hand`는 실행할 때마다 포트를 열고, 포트를 열면 Uno나 Nano가 재시작합니다(약 1.5초 후 `READY` 출력). 그래서 앞선 명령의 `stop`은 다음 명령에서는 사라집니다. 또한 `press --hold` 후 5초 안에 `release`를 보내면 액추에이터가 나와 있는 상태에서 보드가 재시작됩니다: 보드는 움직이지 않고 `OK RELEASE`로 응답하므로, 5초를 기다리거나(스스로 되돌아감) `reset`을 보냅니다. hub는 포트를 계속 열어 두므로 hub의 `STOP`은 `RESET`까지 유지됩니다.

hub에서는 `settings/hub.yaml`에 `hand: linear_actuators`와 `serial_port`(Windows의 데모 노트북에서는 `COM6`, 또는 Arduino IDE나 장치 관리자에 표시되는 포트. Mac에서는 Uno의 경우 `/dev/cu.usbmodem…`, `ls /dev/cu.*`로 확인)를 설정합니다. `go_to_spot`은 로그만 남깁니다: 팀원이 액추에이터를 들고 있거나 밀어 주고, orchestrator는 2초 동안 이동을 표시합니다. 앱에서 발표자의 확인을 기다리는 기능(위키 Modules)은 구현되지 않았습니다.
