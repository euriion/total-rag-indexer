환경 변수가 없는 시험은 건너뜁니다. 모두 로컬에서 돌고 클라우드에는 접속하지 않습니다.

```bash
docker run -d -p 15432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17-alpine
docker run -d -p 18080:8080 -p 15051:50051 -e AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED=true -e PERSISTENCE_DATA_PATH=/var/lib/weaviate -e CLUSTER_HOSTNAME=node1 semitechnologies/weaviate:1.34.0
docker run -d -p 18085:8085 gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators gcloud emulators firestore start --host-port=0.0.0.0:8085
docker run -d -p 14443:4443 fsouza/fake-gcs-server -scheme http -port 4443 -public-host 127.0.0.1:14443
docker run -d -p 11000:10000 mcr.microsoft.com/azure-storage/azurite azurite-blob --blobHost 0.0.0.0
docker run -d -p 12222:22 atmoz/sftp:alpine user:pass:1001:100:docs

export TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:15432/postgres
export TEST_WEAVIATE=127.0.0.1:18080:15051 FIRESTORE_EMULATOR_HOST=127.0.0.1:18085
export STORAGE_EMULATOR_HOST=http://127.0.0.1:14443 TEST_SFTP=127.0.0.1:12222
export AZURITE_CONNECTION_STRING='...'   # Azurite 문서에 있는 공개 시험용 접속 문자열
pytest
```

관리 화면과 스케줄 시험(`test_web.py`, `test_jobs.py`)은 PostgreSQL 만 있으면 됩니다. SFTP 키 시험은 `sshd` 가 있을 때만 돕니다.
