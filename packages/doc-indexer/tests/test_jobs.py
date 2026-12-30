"""스케줄, 실행, 화면에서 관리하는 저장소. 실행은 실제로 별도 프로세스를 띄워 돌린다."""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from doc_indexer.config import ConfigError, Secret, load_config
from doc_indexer.jobs import Jobs, Scheduler, next_run
from doc_indexer.managed import InputError, Sources, draft_config, read_form, with_managed
from doc_indexer.probe import probe

HERE = Path(__file__).parent


@pytest.fixture
def jenv(env, monkeypatch, tmp_path):
    """벡터 저장소를 파일로 바꿔 다른 프로세스에서도 볼 수 있게 한다."""
    env.raw["store"] = {"type": "helpers:FileStore", "path": str(tmp_path / "store")}
    env.raw["web"] = {"local_roots": [str(tmp_path)]}
    env.reload()
    env.sql("UPDATE doc_indexer.indexes SET store_target='file' WHERE name=%s", env.config.index)
    monkeypatch.setenv("PYTHONPATH", str(HERE))
    monkeypatch.setenv("DOC_INDEXER_SECRET_KEY", Fernet.generate_key().decode())
    env.jobs = Jobs(env.config.dsn, env.config.index)
    env.sources = Sources(env.config)
    env.stored = lambda: "\n".join(p.read_text("utf-8") for p in (tmp_path / "store").glob("*"))
    env.job = lambda id: dict(zip(("status", "result", "error", "restarts"), env.sql(
        "SELECT status, result, error, restarts FROM doc_indexer.jobs WHERE id=%s", id)[0]))
    env.tick = lambda: Scheduler(str(env.path), "tick").run()
    return env


def wait_until(ready, seconds=20):
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end, "기다리던 일이 일어나지 않았다"
        time.sleep(0.1)


def add_local(env, name, path, **extra):
    Path(path).mkdir(exist_ok=True)
    d = read_form(env.config, {"name": name, "type": "local", "path": str(path), **extra}, None)
    env.sources.create(d, "시험")


def test_cron():
    at = datetime(2026, 12, 30, 5, 0, tzinfo=timezone.utc)
    assert next_run("0 2 * * *", "Asia/Seoul", at) == datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc)
    for bad in ("", "61 * * * *", "0 0 30 2 *", "* * * * * *"):
        with pytest.raises(InputError):
            next_run(bad, "Asia/Seoul")
    for bad in ("서울", "../etc/passwd", ""):
        with pytest.raises(InputError):
            next_run("0 2 * * *", bad)


def test_schedule_fires_once_after_downtime_and_indexes(jenv):
    jenv.write("a.txt", "연차휴가는 15일이다")
    id = jenv.jobs.save_schedule(None, "새벽", None, "*/5 * * * *", "Asia/Seoul", "시험")
    jenv.tick()
    assert not jenv.sql("SELECT 1 FROM doc_indexer.jobs WHERE index_name=%s", jenv.config.index)
    jenv.sql("UPDATE doc_indexer.schedules SET next_run_at=now()-interval '3 hours' WHERE id=%s", id)  # 세 시간 꺼져 있었다
    jenv.tick()
    rows = jenv.sql("SELECT id, status, trigger, result FROM doc_indexer.jobs WHERE index_name=%s", jenv.config.index)
    assert len(rows) == 1 and rows[0][1:3] == ("succeeded", "schedule")
    assert rows[0][3]["outcomes"] == {"indexed": 1} and rows[0][3]["sources"]["local"]["new"] == 1
    assert "15일" in jenv.stored()
    assert jenv.sql("SELECT next_run_at>now() FROM doc_indexer.schedules WHERE id=%s", id)[0][0]
    assert str(jenv.runs("a.txt")[0]["job_id"]) == str(rows[0][0])


def test_overlapping_schedule_is_skipped_and_two_schedulers_do_not_double_fire(jenv):
    id = jenv.jobs.save_schedule(None, "s", None, "*/5 * * * *", "Asia/Seoul", "시험")
    due = lambda: jenv.sql("UPDATE doc_indexer.schedules SET next_run_at=now()-interval '1 s' WHERE id=%s", id)  # noqa: E731
    due()
    ts = [threading.Thread(target=jenv.jobs.fire_due) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    due()
    jenv.jobs.fire_due()
    assert [r[0] for r in jenv.sql("SELECT status FROM doc_indexer.jobs WHERE schedule_id=%s ORDER BY created_at", id)] == ["queued", "skipped"]


def test_paused_schedule_does_not_catch_up(jenv):
    id = jenv.jobs.save_schedule(None, "s", None, "*/5 * * * *", "Asia/Seoul", "시험")
    jenv.jobs.set_schedule_enabled(id, False, "시험")
    assert jenv.jobs.fire_due() == 0
    jenv.jobs.set_schedule_enabled(id, True, "시험")
    assert jenv.jobs.fire_due() == 0


def test_job_only_touches_its_sources(jenv, tmp_path):
    add_local(jenv, "둘째", tmp_path / "second")
    jenv.write("a.txt", "첫째 문서")
    (tmp_path / "second" / "b.txt").write_text("둘째 문서", "utf-8")
    id = jenv.jobs.start("둘째", ["둘째"], "시험")
    assert jenv.jobs.start("둘째", ["둘째"], "시험") == id  # 두 번 눌러도 하나
    jenv.tick()
    assert jenv.job(id)["status"] == "succeeded"
    assert "둘째" in jenv.stored() and "첫째" not in jenv.stored()


def test_disabled_source_waits_and_deleted_source_leaves_the_index(jenv, tmp_path):
    add_local(jenv, "둘째", tmp_path / "second")
    (tmp_path / "second" / "b.txt").write_text("둘째 문서", "utf-8")
    jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    (tmp_path / "second" / "c.txt").write_text("나중 문서", "utf-8")
    cfg = with_managed(jenv.config)
    from doc_indexer.pipeline import scan
    scan(cfg, jenv.state)
    jenv.sources.set_enabled("둘째", False, "시험")
    assert jenv.state.claim("w") is None  # 설정을 먼저 읽어 둔 작업자도 끈 저장소의 문서를 잡지 않는다
    jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    assert "둘째" in jenv.stored() and "나중" not in jenv.stored()

    assert jenv.sources.delete("둘째", "시험") == 2
    id = jenv.jobs.start("지우기", ["둘째"], "시험", kind="work")
    jenv.tick()
    assert jenv.job(id)["result"]["outcomes"] == {"deleted": 2} and jenv.stored() == ""


def test_mass_delete_is_blocked_until_allowed(jenv):
    for i in range(12):
        jenv.write(f"{i}.txt", f"문서 {i}")
    jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    for p in jenv.docs.iterdir():
        p.unlink()
    id = jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    j = jenv.job(id)
    assert j["status"] == "failed" and j["result"]["sources"]["local"]["blocked"] == {"gone": 12, "total": 12} and jenv.stored()
    id = jenv.jobs.start("local", ["local"], "시험", allow_mass_delete=True)
    jenv.tick()
    assert jenv.job(id)["result"]["outcomes"] == {"deleted": 12} and not jenv.stored()


def test_reprocess_only_the_chosen_document(jenv):
    jenv.write("a.txt", "가나다")
    jenv.write("b.txt", "라마바")
    jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    n, id = jenv.jobs.reprocess([jenv.doc("a.txt")["doc_id"], "없는 문서"], "시험")
    jenv.tick()
    assert n == 1 and jenv.job(id)["result"]["outcomes"] == {"indexed": 1}
    assert len(jenv.runs("a.txt")) == 2 and len(jenv.runs("b.txt")) == 1


def test_killed_job_is_resumed(jenv):
    """파서가 프로세스를 통째로 죽여도 다른 문서는 끝나고, 스케줄러는 살아 있다."""
    jenv.raw["parser"]["converter"] = "helpers:killer"  # .docx 를 만나면 프로세스를 죽인다
    jenv.raw["worker"].update(lease_seconds=1)
    jenv.reload()
    jenv.write("a.docx", "x")
    jenv.write("b.txt", "멀쩡한 문서")
    id = jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    assert jenv.job(id)["restarts"] >= 1
    for _ in range(12):  # 남은 문서는 임대가 끝난 뒤 재시도 실행이 이어받는다
        if jenv.doc("a.docx")["status"] == "failed":
            break
        time.sleep(1.1)
        jenv.tick()
    assert jenv.doc("a.docx")["status"] == "failed" and jenv.doc("b.txt")["status"] == "indexed"
    assert jenv.job(id)["status"] in ("succeeded", "warning")


def test_job_with_document_awaiting_retry_is_not_called_success(jenv):
    jenv.raw["parser"]["converter"] = "helpers:broken"
    jenv.raw["worker"]["retry_seconds"] = 3600
    jenv.reload()
    jenv.write("a.docx", "x")
    id = jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    assert jenv.job(id)["status"] == "warning" and jenv.doc("a.docx")["status"] == "pending"
    jenv.sql("UPDATE doc_indexer.documents SET next_attempt_at=now() WHERE index_name=%s", jenv.config.index)
    jenv.tick()  # 때가 되면 스케줄이 없어도 다시 해 본다
    assert jenv.doc("a.docx")["attempts"] == 2


def test_stalled_job_gives_up(jenv):
    id = jenv.jobs.start("전체", None, "시험")
    for i in range(5):
        assert jenv.jobs.claim(f"w{i}") == id
        jenv.jobs.interrupted()  # 임대가 살아 있으면 건드리지 않는다
        assert jenv.job(id)["status"] == "running"
        jenv.sql("UPDATE doc_indexer.jobs SET lease_until=now()-interval '1 s' WHERE id=%s", id)
        jenv.jobs.interrupted()
    assert jenv.job(id)["status"] == "failed" and jenv.jobs.claim("w") is None


def test_cancel(jenv):
    id = jenv.jobs.start("전체", None, "시험")
    jenv.jobs.cancel(id, "시험")
    assert jenv.job(id)["status"] == "cancelled" and jenv.jobs.claim("w") is None

    jenv.raw["parser"]["converter"] = "helpers:slow"  # .docx 하나에 1초
    jenv.reload()
    for i in range(20):
        jenv.write(f"{i}.docx", "x")
    id = jenv.jobs.start("전체", None, "시험")
    t = threading.Thread(target=lambda: subprocess.run([sys.executable, "-m", "doc_indexer", "-c", str(jenv.path), "tick"]))
    t.start()
    wait_until(lambda: jenv.sql("SELECT 1 FROM doc_indexer.runs WHERE job_id=%s", id))
    jenv.jobs.cancel(id, "시험")
    t.join(30)
    assert jenv.job(id)["status"] == "cancelled"
    assert jenv.sql("SELECT count(*) FROM doc_indexer.runs WHERE job_id=%s", id)[0][0] < 5
    jenv.tick()  # 취소로 남은 문서를 재시도가 몰래 이어서 하지 않는다
    assert jenv.state.summary()["status"]["pending"] > 10


def test_scheduler_loop_stops_cleanly(jenv):
    jenv.raw["scheduler"] = {"poll_seconds": 1}
    jenv.raw["parser"]["converter"] = "helpers:slow"
    jenv.reload()
    for i in range(20):
        jenv.write(f"{i}.docx", "x")
    id = jenv.jobs.start("전체", None, "시험")
    p = subprocess.Popen([sys.executable, "-m", "doc_indexer", "-c", str(jenv.path), "scheduler"])
    wait_until(lambda: jenv.sql("SELECT 1 FROM doc_indexer.runs WHERE job_id=%s", id))
    p.terminate()
    assert p.wait(15) == 0
    assert jenv.job(id)["status"] == "queued"  # 다음 스케줄러가 이어서 한다


# -- 비밀 값 --------------------------------------------------------------------
SFTP = {"name": "파일서버", "type": "sftp", "host": "a.example", "username": "u", "path": "/", "host_key": "ssh-ed25519 AAAA",
        "password_env.mode": "value", "password_env": "아주비밀 값!"}


def test_secret_is_encrypted_and_never_printed(jenv):
    d = read_form(jenv.config, SFTP, None)
    jenv.sources.create(d, "시험")
    raw = json.dumps(jenv.sql("SELECT to_jsonb(m) FROM doc_indexer.managed_sources m WHERE index_name=%s", jenv.config.index)[0][0], ensure_ascii=False)
    assert "아주비밀" not in raw
    cfg = with_managed(jenv.config)
    s = next(s for s in cfg.sources if s.name == "파일서버")
    assert s.options["password_env"] == "아주비밀 값!" and isinstance(s.options["password_env"], Secret)
    assert "아주비밀" not in repr(cfg.sources) and cfg.redact("틀림: 아주비밀 값!") == "틀림: ***"


def test_wrong_key_breaks_only_that_source(jenv, monkeypatch):
    jenv.sources.create(read_form(jenv.config, SFTP, None), "시험")
    jenv.write("a.txt", "내용")
    monkeypatch.setenv("DOC_INDEXER_SECRET_KEY", Fernet.generate_key().decode())
    id = jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    j = jenv.job(id)
    assert j["status"] == "warning" and "비밀 값을 풀 수 없습니다" in j["result"]["sources"]["파일서버"]["error"]
    assert j["result"]["outcomes"] == {"indexed": 1}


def test_key_rotation(jenv, monkeypatch):
    jenv.sources.create(read_form(jenv.config, SFTP, None), "시험")
    old = os.environ["DOC_INDEXER_SECRET_KEY"]
    monkeypatch.setenv("DOC_INDEXER_SECRET_KEY", Fernet.generate_key().decode() + "," + old)
    assert not any(s.broken for s in with_managed(jenv.config).sources)


def test_secret_is_bound_to_its_source_and_server(jenv):
    jenv.sources.create(read_form(jenv.config, SFTP, None), "시험")
    row = jenv.sources.get("파일서버")
    keep = {**SFTP, "password_env.mode": "keep", "password_env": ""}
    assert draft_config(jenv.sources.vault, read_form(jenv.config, {**keep, "path": "/other"}, row)).options["password_env"] == "아주비밀 값!"
    with pytest.raises(InputError):
        read_form(jenv.config, {**keep, "host": "evil.example"}, row)
    with pytest.raises(ConfigError):
        jenv.sources.vault.open("다른곳", "password_env", row["secrets"]["password_env"])


@pytest.mark.parametrize("form", [
    {"name": "x", "type": "os:system"},
    {"name": "../x", "type": "gcs", "bucket": "b"},
    {"name": "x", "type": "local", "path": "/etc"},
    {"name": "x", "type": "s3", "bucket": "b", "endpoint_url": "https://u:p@h"},
    {"name": "x", "type": "azure", "container": "c", "account_url": "https://evil.example"},
    {**SFTP, "password_env.mode": "env", "password_env.env": "DATABASE_URL"},
    {**SFTP, "password_env.mode": "none"},
    {**SFTP, "port": "99999"},
])
def test_bad_input_is_refused(jenv, form):
    with pytest.raises(InputError):
        read_form(jenv.config, form, None)


def test_drive_address_becomes_folder_id(jenv):
    d = read_form(jenv.config, {"name": "d", "type": "gdrive", "folder_id": "https://drive.google.com/drive/u/0/folders/1AbC_d-9?usp=sharing"}, None)
    assert d.options == {"folder_id": "1AbC_d-9"}


def test_source_moved_from_file_keeps_documents(jenv):
    jenv.write("a.txt", "내용")
    jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    jenv.sources.adopt("local", "시험")
    with pytest.raises(ConfigError):
        jenv.sources.delete("local", "시험")  # 설정 파일에 남아 있으면 지워도 되살아난다
    jenv.raw["sources"] = []
    jenv.reload()
    id = jenv.jobs.start("전체", None, "시험")
    jenv.tick()
    assert jenv.job(id)["status"] == "succeeded" and jenv.job(id)["result"]["outcomes"] == {}
    assert jenv.doc("a.txt")["status"] == "indexed"


def test_probe(jenv):
    s = jenv.config.sources[0]
    assert probe(s)[0] is False  # 빈 폴더
    jenv.write("a.txt", "x")
    jenv.write("b.mp4", "x")
    ok, detail = probe(s)
    assert ok and "파일 2개 중 처리할 문서 1개" in detail and "a.txt" in detail


def test_sftp_with_pasted_keys(jenv, tmp_path, monkeypatch):
    """진짜 OpenSSH 서버에 화면에서 넣는 값(서버 키, 개인 키 내용)만으로 붙는다."""
    if not os.path.exists("/usr/sbin/sshd"):
        pytest.skip("sshd 가 없습니다")
    import getpass
    import socket

    from doc_indexer.sources.sftp import fetch_host_key
    for n in ("host", "user"):
        subprocess.run(["ssh-keygen", "-qt", "ed25519", "-N", "", "-f", tmp_path / n], check=True)
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    if os.geteuid() == 0:  # root 로 띄울 때만 필요하다. Mac 에는 이 폴더가 없다
        os.makedirs("/run/sshd", exist_ok=True)
    (tmp_path / "conf").write_text(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp_path}/host\nAuthorizedKeysFile {tmp_path}/user.pub\n"
                                   "StrictModes no\nPermitRootLogin yes\nPidFile none\nSubsystem sftp internal-sftp\n")
    sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-f", tmp_path / "conf"])
    try:
        for _ in range(50):
            try:
                key, fp = fetch_host_key("127.0.0.1", port)
                break
            except OSError:
                time.sleep(0.1)
        assert key.split()[1] == (tmp_path / "host.pub").read_text().split()[1] and fp.startswith("SHA256:")
        jenv.write("a.txt", "x")
        form = {"name": "s", "type": "sftp", "host": "127.0.0.1", "port": str(port), "username": getpass.getuser(), "path": str(jenv.docs),
                "host_key": key, "private_key_env.mode": "value", "private_key_env": (tmp_path / "user").read_text()}
        assert probe(draft_config(jenv.sources.vault, read_form(jenv.config, form, None)))[0]
        wrong = (tmp_path / "user.pub").read_text().strip()
        ok, detail = probe(draft_config(jenv.sources.vault, read_form(jenv.config, {**form, "host_key": wrong}, None)))
        assert not ok and "BadHostKey" in detail
    finally:
        sshd.terminate()
