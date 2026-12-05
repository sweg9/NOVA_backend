# AWS 개발용 인스턴스

서울 리전의 `t3.small` 한 대에서 데모 집 데이터와 함께 server와 hub를 나란히 실행합니다. 집의 hub와 enclave가
준비되기 전에 실제 API를 상대로 대시보드를 개발하기 위한 것입니다. 설계에 따른 배포가 아닙니다(그것은
`deploy/README.md`와 `deploy/k8s`입니다). 아무도 쓰지 않을 때는 **중지**해 둡니다. 이때는 12 GiB 디스크
요금만 청구됩니다.

```bash
deploy/dev-ec2/launch.sh          # 한 번만: 생성. 스스로 설정을 마치고 중지 상태로 끝남
deploy/dev-ec2/dev.sh start       # API 주소와 SSH 명령을 출력
deploy/dev-ec2/dev.sh stop
```

시작할 때마다 서비스가 뜨기 전에 `main`을 pull하고 패키지를 동기화하므로, 새로 시작하면 최신 코드가 실행됩니다.

## 앱 비밀번호

hub는 APP_PASSWORD_HASH가 생길 때까지 모든 로그인을 거부합니다(C-10: 이 값은 인스턴스에만 있습니다). 앱의 거주자가
한 명이므로 팀 전체가 비밀번호 하나를 씁니다. 채팅이나 공유 로그가 아닌 본인 터미널에서 실행하고,
다른 곳에서 쓰지 않는 비밀번호를 고르세요.

```bash
ssh -t -i ~/Downloads/NOVA.pem ec2-user@<address> sudo /usr/local/bin/sweg9-set-password
```

비밀번호를 두 번 묻고, 해시만 저장한 뒤 hub를 재시작합니다. 비밀번호를 바꾸려면 다시 실행합니다. 이미 열린
세션은 만료될 때까지 유효합니다. 로그: `journalctl -u sweg9-hub -u sweg9-server -f`.

## 대시보드에서 사용하기

hub는 데모 시나리오를 켠 상태(`DEMO_SCENARIOS=1`)로 실행되므로, 앱이 동작을 일으키고 `/ws/app`에서
지켜볼 수 있습니다.

```bash
curl -X POST "http://<address>/scenarios/leave_home/start?speed=2" -b "session=..."    # 또는 new_control
```

개발 서버의 프록시를 `http://<address>`로 지정합니다(Vite: `server.proxy`가 `/api`를 그곳으로 보내고
`/api`를 제거). 프록시를 거치면 `Secure`, `SameSite=Strict` 세션 쿠키가 `localhost`에 유지됩니다.
SSH는 보안 그룹 `NOVA-sg`에서 소유자의 주소에만 열려 있습니다. 80번 포트는 모두에게 열려 있으며,
`/login`을 제외한 모든 라우트는 세션이 필요합니다.

## 초기화와 정리

- 데모 데이터를 처음부터 다시 만들기: `sudo systemctl stop sweg9-hub && sudo -u sweg9 rm /opt/sweg9/backend-server/data/hub/app.db`, 그다음 `cd /opt/sweg9/backend-server && sudo -u sweg9 -H /opt/sweg9/.local/bin/uv run --no-sync backend seed-demo && sudo systemctl start sweg9-hub`.
- 발표가 끝난 뒤: 인스턴스를 종료하고(디스크도 함께 삭제됩니다) `NOVA-sg`를 삭제합니다.
