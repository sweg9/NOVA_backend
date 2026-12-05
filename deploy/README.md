# AWS 배포

2026-11-20 설계에 맞춰 server를 설정하는 방법입니다(위키: [Stack > Deployment on AWS](https://sweg9.github.io/NOVA_document/overview/stack#deployment-on-aws)).

**실행해 본 범위.** 이 경로의 핵심은 2026-11-26 `deploy/aws-test/`로 실제 AWS에서 실행했습니다(k3s 위 server pod, vsock으로 연결된 실제 Nitro Enclave 안의 enclave, enclave의 PCR0에 고정된 KMS, 노트북에서 봉인한 사진). 데모가 필요할 때는 그 테스트가 가장 빨리 되살리는 방법입니다(약 45분). 아래 전체 단계는 아직 한 번에 실행해 보지 않았습니다: TLS와 도메인, 대시보드 pod, Loki와 Grafana, device plugin(테스트에서는 enclave를 systemd로 실행), GHCR의 이미지.

매니페스트의 `nova.example.com`은 server의 도메인을 가리키며, 도메인은 아직 정해지지 않았습니다.

## 1. 인스턴스

- Nitro Enclaves를 지원하고 vCPU 4개, 16 GiB 이상인 EC2 인스턴스 유형, 예를 들어 `m6i.xlarge`(테스트에서 사용). 버스터블 `t3` 유형은 지원하지 않습니다.
- 인스턴스를 시작할 때 enclave 지원을 켭니다.
- Amazon Linux 2023, Loki 파일용 EBS 볼륨.
- S3 버킷에 객체를 넣을 수 있고 enclave를 위해 KMS를 호출할 수 있는 IAM 역할(3단계). server pod가 이 역할의 임시 자격 증명을 enclave에 넘기므로(`aws_credentials: instance_role`), 메타데이터 hop 제한을 2로 해서 시작합니다: `--metadata-options HttpTokens=required,HttpPutResponseHopLimit=2`.

## 2. Enclave와 k3s

```bash
sudo dnf install -y aws-nitro-enclaves-cli aws-nitro-enclaves-cli-devel
# /etc/nitro_enclaves/allocator.yaml: 테스트와 같이 cpu_count: 2, memory_mib: 8192 (torch와 모델용)
sudo systemctl enable --now nitro-enclaves-allocator.service
curl -sfL https://get.k3s.io | sh -
kubectl label node "$(hostname)" aws-nitro-enclaves-k8s-dp=enabled
```

그다음 AWS의 Nitro Enclaves Kubernetes device plugin을 노드에 설치합니다. `deploy/k8s/server/ml-engine.yaml`은 그 리소스 `aws.ec2.nitro/nitro_enclaves`를 요청합니다.

## 3. KMS와 S3

- **KMS 키.** hub의 IAM 사용자는 `GenerateDataKey`를 호출할 수 있습니다. `Decrypt`는 `kms:RecipientAttestation:ImageSha384` 조건이 공개된 enclave 이미지의 PCR0와 같을 때만 허용됩니다(C-05). 새 enclave 이미지마다 PCR0가 새로 바뀌므로 정책도 함께 갱신합니다.
- **S3 버킷.** 비공개, 퍼블릭 액세스 차단, 버전 관리 켜짐, KMS 키로 암호화. 봉인된 사진과 모델 파일을 보관합니다.

## 4. 이미지

GitHub Actions가 이미지를 빌드해 GHCR에 push합니다.
- `backend-server`: server.
- `ml-engine`: `ml-engine.eif`를 담고 있으며, `deploy/enclave/Dockerfile`(ai-engine과 enclave 프로그램)에서 `nitro-cli build-enclave`로 빌드합니다. 그 이미지는 2 GiB 이하로 유지해야 빌드가 실패하지 않으며, linuxkit에 약 5 GB의 여유 RAM을 주어야 합니다: `deploy/aws-test/bootstrap.sh`처럼 빌드하는 동안 allocator를 멈춥니다.
- `NOVA_frontend`(`dashboard/`): 대시보드(웹 앱).

## 5. 비밀값, 설정, 매니페스트

여기 있는 어떤 것도 커밋하지 않습니다(C-10).

```bash
kubectl apply -f deploy/k8s/namespaces.yaml
kubectl create secret generic app -n sweg9 --from-literal=HUB_TOKEN=...
kubectl create secret generic grafana -n logging --from-literal=GRAFANA_ADMIN_PASSWORD=...
kubectl create secret generic loki-push -n logging --from-literal=users='hub:<htpasswd hash>'
kubectl create secret tls nova-tls -n sweg9 --cert=... --key=...      # logging에도 똑같이
kubectl create configmap server-settings -n sweg9 --from-file=settings/server.yaml
kubectl create configmap enclave-settings -n sweg9 --from-file=settings/risk.yaml --from-file=settings/enclave.yaml \
  --from-file=ai-engine.yaml=../NOVA_AI/settings.yaml   # enclave 이미지를 빌드한 NOVA_AI 커밋의 것
kubectl apply -k deploy/k8s
```

server는 세 enclave 파일을 모두 마운트하고, 새 vsock 연결마다 `init`으로 보냅니다(위키: Hub messages > The enclave link). 파일 하나를 바꾼 뒤에는 server pod를 재시작합니다. enclave는 NOVA_AI의 설정이 바뀐 경우에만 모델을 다시 불러옵니다. server는 표준 asyncio 루프에서 실행되어야 합니다(`backend server`가 이를 설정합니다). uvloop은 vsock 소켓을 연결하지도, 스트리밍하지도 못합니다.

**Nitro Enclave 없이**(개발): 같은 프로그램을 일반 프로세스로 실행하고(`uv run backend enclave --tcp 127.0.0.1:5000 --engine-root ../NOVA_AI`), `settings/server.yaml`에 `enclave_transport: tcp`, `enclave_host: 127.0.0.1`, `aws_credentials: none`을 설정합니다. 이때는 `decide`만 응답합니다. KMS는 증명된 enclave 밖에서는 봉인된 사진을 열어 주지 않으므로, 사진이 필요한 단계는 모두 응답을 받지 못하고 hub는 안전한 쪽에 머뭅니다.

## 6. hub

집의 노트북에서, KMS 키에 대해 `GenerateDataKey`만 호출할 수 있는 AWS 자격 증명으로 실행합니다.

```bash
HUB_TOKEN=... APP_PASSWORD_HASH=... uv run backend hub
```

같은 노트북의 Alloy 에이전트가 `loki-push` 사용자로 `data/hub/hub.log`를 `https://nova.example.com/loki/api/v1/push`에 push합니다.
