# AWS 설계의 짧은 테스트

**2026-11-26에 실행했고 처음부터 끝까지 동작했습니다:** 노트북 카메라로 찍은 사진을 hub에서 KMS로 봉인했고,
server는 열지 않은 채로 전달했으며, Nitro Enclave 안에서만 열렸습니다(KMS가 PCR0를 확인). enclave의
YOLO가 노트북 앞의 사람을 찾아내 안전 gate가 이동을 취소했습니다(C-04, C-05, FR-10).
m6i.xlarge를 약 1시간 사용한 뒤 모두 삭제했습니다. 이 실행에서 찾아 고친 문제: uvloop은 vsock을 쓸 수 없음(이제
server는 표준 asyncio 루프에서 실행), KMS 실패가 hub의 작업을 죽임(이제 사진은 집에 남음),
2 GiB를 넘는 enclave 이미지, enclave 안의 PATH, allocator 옆에서 linuxkit이 쓸 메모리.

서울 리전의 `m6i.xlarge` 한 대를 몇 시간 쓰고 바로 삭제합니다: k3s 위의 server pod, vsock으로 연결된 실제
Nitro Enclave 안의 enclave 프로그램, 그리고 노트북에서 KMS로 봉인해 enclave 안에서만 여는 사진
(C-05). 인스턴스가 실행되는 동안 시간당 약 $0.25이며, 끝난 뒤에는 아무것도 남지 않습니다. 전체 배포
(도메인, TLS, 대시보드, 로깅, ml-engine pod)는 `deploy/README.md`에 있습니다.

이 테스트에서 빠진 것: TLS와 도메인(80번 포트의 평문 HTTP), 대시보드, Loki와 Grafana, Nitro
Enclaves device plugin(enclave는 호스트에서 systemd로 실행). 컨트롤 검출기와 효과 확인 모델은
아직 저장소에 가중치가 없으므로, enclave는 사람 검출기(COCO `yolo11s`)만 불러오고 나머지 모델
단계는 안전한 쪽으로 응답합니다.

```bash
deploy/aws-test/launch.sh            # KMS 키, 인스턴스 역할, 인스턴스 생성. 주소를 출력
deploy/aws-test/setup.sh <address>   # 그곳에서 kmstool, enclave 이미지, EIF, server를 빌드(30~45분)한 뒤
                                     # 그 enclave의 PCR0만 이 키로 Decrypt할 수 있게 함
deploy/aws-test/hub-test.sh <address>   # 내 터미널에서: 이 노트북의 hub를 테스트 server에 연결
deploy/aws-test/teardown.sh          # 인스턴스, 역할, 키를 삭제(키는 7일 후)
```

`hub-test.sh`는 `setup.sh`가 출력한 HUB_TOKEN과 테스트 앱의 비밀번호를 묻습니다. 그다음 다른
터미널에서 로그인하고 로봇을 어딘가로 보냅니다: 이동 전 안전 gate가 노트북 카메라로 사진을 찍어
KMS로 봉인하고, enclave가 이를 열어 사람이 있는지 찾습니다(FR-10).

```bash
curl -si http://<address>/api/login -H 'content-type: application/json' -d '{"password":"..."}' | grep -i set-cookie
curl -s http://<address>/api/robot/route -H 'content-type: application/json' -H 'Cookie: session=...' \
  -d '{"stops":["living_wall_1"]}'
```

인스턴스에서: `sudo nitro-cli describe-enclaves`, `kubectl -n sweg9 logs deploy/server`.
`sudo nitro-cli console --enclave-name ml-engine`은 디버그 모드에서만 동작하는데, 테스트에서는 디버그 모드를 쓰지 않습니다(디버그 모드에서는 PCR이
모두 0이 되어 KMS가 거부합니다).
