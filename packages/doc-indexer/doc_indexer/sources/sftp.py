"""SFTP. 서버의 호스트 키를 반드시 확인한다."""
from __future__ import annotations

import base64
import hashlib
import io
import socket
import stat
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import paramiko

from ..config import env
from ..model import SourceObject


def _split_key(line: str) -> tuple[str, bytes]:
    parts = line.split()
    if len(parts) < 2:
        raise ValueError("서버 키는 'ssh-ed25519 AAAA...' 모양이어야 합니다")
    return parts[0], base64.b64decode(parts[1], validate=True)


def _load_private_key(text: str, passphrase: str | None) -> paramiko.PKey:
    for cls in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return cls.from_private_key(io.StringIO(text), password=passphrase)
        except paramiko.PasswordRequiredException:
            raise
        except Exception:  # 종류가 다르면 다음 것으로 읽어 본다
            continue
    raise ValueError("개인 키를 읽을 수 없습니다. 키 내용이나 암호를 확인하세요")


def fetch_host_key(host: str, port: int = 22) -> tuple[str, str]:
    """서버가 내놓는 키와 지문. 맞는 서버인지는 사람이 지문을 대조해 확인해야 한다."""
    with socket.create_connection((host, port), timeout=15) as sock:
        t = paramiko.Transport(sock)
        try:
            t.start_client(timeout=15)
            key = t.get_remote_server_key()
        finally:
            t.close()
    digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
    return f"{key.get_name()} {key.get_base64()}", f"SHA256:{digest}"


class SFTPSource:
    def __init__(self, host: str, username: str, path: str, port: int = 22, known_hosts: str = "~/.ssh/known_hosts",
                 password_env: str | None = None, private_key_path: str | None = None, passphrase_env: str | None = None,
                 host_key: str | None = None, private_key_env: str | None = None):
        self.host, self.port, self.username = host, port, username
        self.root = PurePosixPath(path)
        self.known_hosts = Path(known_hosts).expanduser()
        self.password, self.passphrase = env(password_env), env(passphrase_env)
        self.key_path = str(Path(private_key_path).expanduser()) if private_key_path else None
        self.host_key, self.private_key = host_key, env(private_key_env)  # 파일 대신 값으로 줄 때
        self._ssh: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None

    def _connect(self) -> paramiko.SFTPClient:
        if self._ssh and (t := self._ssh.get_transport()) and t.is_active():
            return self._sftp
        ssh = paramiko.SSHClient()
        # 모르는 서버면 기본 정책(RejectPolicy)이 접속을 끊는다
        if self.host_key:
            key = paramiko.PKey.from_type_string(*_split_key(self.host_key))
            name = self.host if self.port == 22 else f"[{self.host}]:{self.port}"
            ssh.get_host_keys().add(name, key.get_name(), key)
        else:
            ssh.load_host_keys(str(self.known_hosts))
        pkey = _load_private_key(self.private_key, self.passphrase) if self.private_key else None
        own = bool(self.password or self.key_path or pkey)
        ssh.connect(self.host, self.port, self.username, password=self.password, key_filename=self.key_path, pkey=pkey,
                    passphrase=self.passphrase, timeout=30, allow_agent=not own, look_for_keys=not own)
        ssh.get_transport().set_keepalive(30)
        self._ssh, self._sftp = ssh, ssh.open_sftp()
        self._sftp.get_channel().settimeout(120)
        return self._sftp

    @staticmethod
    def _version(st: paramiko.SFTPAttributes) -> str:
        return f"{st.st_mtime}-{st.st_size}"

    def list(self) -> Iterator[SourceObject]:
        sftp = self._connect()
        folders = [self.root]
        while folders:
            folder = folders.pop()
            for st in sftp.listdir_attr(str(folder)):
                p = folder / st.filename
                if stat.S_ISDIR(st.st_mode):
                    folders.append(p)
                elif stat.S_ISREG(st.st_mode):  # 심볼릭 링크는 따라가지 않는다
                    yield SourceObject(str(p.relative_to(self.root)), st.filename, self._version(st),
                                       f"sftp://{self.host}:{self.port}{p}", st.st_size,
                                       datetime.fromtimestamp(st.st_mtime, timezone.utc))

    def fetch(self, obj: SourceObject, path: Path) -> None:
        sftp, remote = self._connect(), str(self.root / obj.key)
        sftp.get(remote, str(path))
        # 받는 사이에 덮어쓴 파일이면 앞뒤가 섞였을 수 있다.
        if (now := self._version(sftp.stat(remote))) != obj.version:
            raise RuntimeError(f"목록을 읽은 뒤에 파일이 바뀌었습니다 ({obj.version} → {now})")
