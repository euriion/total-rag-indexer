"""SOURCES.csv 에 적힌 샘플 문서를 원래 출처에서 내려받는다. 표준 라이브러리만 쓴다.

    python sample-docs/download.py                   # 없는 파일만 모두 받는다
    python sample-docs/download.py hwp hwpx          # 폴더를 골라 받는다
    python sample-docs/download.py --list            # 받지 않고 있는지만 본다
    python sample-docs/download.py --accept-changed  # 출처에서 내용이 바뀐 파일도 받는다

받은 파일은 SHA-256 으로 확인하고, 이미 있는 파일은 덮어쓰지 않는다.
문서의 권리는 원저작자에게 있다. 이용 조건은 SOURCES.csv 를 본다.
"""

import argparse
import csv
import hashlib
import html
import http.cookiejar
import io
import json
import re
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
USER_AGENT = "Mozilla/5.0 (compatible; sample-docs-downloader/1.0)"
PORTAL = "https://www.data.go.kr"
DELAY = 0.5  # 같은 사이트에 잇달아 요청할 때 쉬는 시간(초)


class DownloadError(Exception):
    pass


def nfc(text: str) -> str:
    """맥은 한글 이름을 자모로 풀어 두므로 비교 전에 합친다."""
    return unicodedata.normalize("NFC", text)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # python.org 판 맥용 Python 은 인증서 목록이 비어 있을 수 있어 시스템 것을 쓴다
    if not context.cert_store_stats()["x509_ca"] and Path("/etc/ssl/cert.pem").exists():
        context.load_verify_locations("/etc/ssl/cert.pem")
    return context


class Site:
    """사이트 하나와의 연결. 쿠키를 이어 쓰고, 한 번에 하나씩 천천히 요청한다."""

    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl_context()),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.pages: dict[str, str] = {}

    def get(self, url: str, form: dict | None = None, referer: str | None = None) -> bytes:
        headers = {"User-Agent": USER_AGENT}
        if referer:
            headers["Referer"] = referer
        if form is not None:
            headers["X-Requested-With"] = "XMLHttpRequest"
        body = urllib.parse.urlencode(form).encode() if form is not None else None
        for attempt in range(3):
            time.sleep(DELAY)
            try:
                with self.opener.open(urllib.request.Request(url, body, headers), timeout=60) as response:
                    return response.read()
            except urllib.error.HTTPError as error:
                if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise DownloadError(f"HTTP {error.code}") from error
            except OSError as error:
                if attempt == 2:
                    raise DownloadError(f"연결 실패: {error}") from error
            time.sleep(3 * (attempt + 1))
        raise DownloadError("받지 못했습니다")

    def page(self, url: str) -> str:
        if url not in self.pages:
            self.pages[url] = self.get(url).decode("utf-8", "replace")
        return self.pages[url]


# ── 출처별로 실제 파일을 찾는 법 ──


def from_portal(site: Site, url: str, suffix: str):
    """공공데이터포털. 화면의 다운로드 단추와 같은 순서로 요청한다."""
    found = re.search(r"fn_fileDataDown\('([^']*)',\s*'([^']*)',\s*'([^']*)',\s*'([^']*)'", site.page(url))
    if not found:
        raise DownloadError("페이지에서 다운로드 단추를 찾지 못했습니다")
    pk, detail, attachment, number = found.groups()
    form = {"publicDataPk": pk, "publicDataDetailPk": detail, "atchFileId": attachment, "fileDetailSn": number, "publicDataTyCode": "PR0051"}
    info = json.loads(site.get(f"{PORTAL}/tcs/dss/selectFileDataDownload.do", form, url))
    if info.get("status") is not True:
        raise DownloadError(info.get("error") or "포털이 파일 정보를 주지 않았습니다")
    target = {"atchFileId": info["atchFileId"], "fileDetailSn": info["fileDetailSn"]}
    # 포털은 많이 받으면 자동 입력 방지 확인을 요구한다. 우회하지 않고 사람에게 넘긴다
    if json.loads(site.get(f"{PORTAL}/cmm/cmm/check-limit.json", target, url)).get("needCaptcha"):
        raise DownloadError("포털이 자동 입력 방지 확인을 요구합니다. 브라우저에서 직접 받아 주세요")
    name = (info.get("dataSetFileDetailInfo") or {}).get("dataNm") or "file"
    yield site.get(f"{PORTAL}/cmm/cmm/fileDownload.do?" + urllib.parse.urlencode({**target, "dataNm": name}), referer=url)


def from_briefing(site: Site, url: str, suffix: str):
    """정책브리핑. 보도자료의 첨부 가운데 확장자가 같은 것을 차례로 받는다."""
    if suffix == ".html":
        yield site.get(url)
        return
    links = re.findall(r'<a href="(/common/download\.do\?[^"]+)">(.*?)</a>', site.page(url), re.S)
    for link, label in links:
        name = html.unescape(re.sub(r"<[^>]+>", "", label)).strip()
        if name.lower().endswith(suffix):
            yield site.get(urllib.parse.urljoin(url, html.unescape(link)), referer=url)


def from_github(site: Site, url: str, suffix: str):
    yield site.get(url.replace("https://github.com/", "https://raw.githubusercontent.com/", 1).replace("/blob/", "/", 1))


def from_wikimedia(site: Site, url: str, suffix: str):
    yield site.get(url.replace("/wiki/File:", "/wiki/Special:FilePath/", 1))


def from_page(site: Site, url: str, suffix: str):
    yield site.get(url)


FINDERS = {
    "www.data.go.kr": from_portal,
    "www.korea.kr": from_briefing,
    "github.com": from_github,
    "commons.wikimedia.org": from_wikimedia,
}


def pick(candidates, row: dict) -> tuple[bytes | None, bytes | None]:
    """(지문이 같은 파일, 지문이 다른 첫 파일)을 돌려준다. 출처가 zip 으로 묶어 주면 안에서도 찾는다."""
    changed = None
    suffix = Path(row["파일"]).suffix.lower()
    for data in candidates:
        if sha256(data) == row["SHA-256"]:
            return data, None
        members = []
        if data[:2] == b"PK":
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    for item in archive.infolist():
                        if item.file_size == int(row["크기(바이트)"]) and sha256(content := archive.read(item)) == row["SHA-256"]:
                            return content, None
                    members = archive.namelist()
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                pass
        # 바뀐 파일로 볼 수 있는 것만 남긴다. 오류 페이지나 여러 문서를 묶은 zip 은 아니다
        is_error_page = suffix != ".html" and data.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html"))
        is_bundle = any(name.lower().endswith(suffix) for name in members)
        if changed is None and data and not is_error_page and not is_bundle:
            changed = data
    return None, changed


def download(site: Site, row: dict, target: Path, accept_changed: bool) -> str:
    host = urllib.parse.urlparse(row["URL"]).netloc
    try:
        same, changed = pick(FINDERS.get(host, from_page)(site, row["URL"], target.suffix.lower()), row)
    except (DownloadError, ValueError, KeyError) as error:
        return f"실패: {error}"
    # 웹 페이지는 볼 때마다 조금씩 달라져 지문이 맞을 수 없다
    live_page = target.suffix.lower() == ".html" and host != "github.com"
    data = same or (changed if accept_changed or live_page else None)
    if data is None:
        return "실패: 출처의 파일이 바뀌었습니다 (--accept-changed 로 받을 수 있습니다)" if changed else "실패: 맞는 파일을 찾지 못했습니다"
    target.parent.mkdir(parents=True, exist_ok=True)
    # 받다가 멈춰도 반쪽 파일이 남지 않게 다 쓴 뒤 이름을 바꾼다
    partial = target.with_name(target.name + ".part")
    partial.write_bytes(data)
    partial.replace(target)
    return "받음" if same else "받음 (내용이 목록과 다름)"


def main() -> int:
    parser = argparse.ArgumentParser(description="샘플 문서를 원래 출처에서 내려받는다")
    parser.add_argument("folders", nargs="*", help="받을 폴더(형식). 없으면 모두")
    parser.add_argument("--dest", type=Path, default=HERE, help="저장할 곳 (기본: sample-docs)")
    parser.add_argument("--list", action="store_true", help="받지 않고 있는지만 본다")
    parser.add_argument("--accept-changed", action="store_true", help="출처에서 내용이 바뀐 파일도 받는다")
    args = parser.parse_args()

    with open(HERE / "SOURCES.csv", encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    known = {row["파일"].split("/")[0] for row in rows}
    if unknown := set(args.folders) - known:
        parser.error(f"없는 폴더: {', '.join(sorted(unknown))}. 고를 수 있는 것: {', '.join(sorted(known))}")
    rows = [row for row in rows if not args.folders or row["파일"].split("/")[0] in args.folders]

    root = args.dest.resolve()
    present = {nfc(str(p.relative_to(root))) for p in root.rglob("*") if p.is_file()} if root.exists() else set()
    missing = [row for row in rows if nfc(row["파일"]) not in present]
    print(f"{len(rows)}개 중 {len(rows) - len(missing)}개가 이미 있습니다")
    if args.list:
        for row in missing:
            print(f"없음  {row['파일']}  {row['URL']}")
        return 0

    by_host: dict[str, list[dict]] = {}
    for row in missing:
        by_host.setdefault(urllib.parse.urlparse(row["URL"]).netloc, []).append(row)

    def run(host_rows: list[dict]) -> list[tuple[dict, str]]:
        site, results = Site(), []
        for row in host_rows:
            result = download(site, row, root / row["파일"], args.accept_changed)
            print(f"{result}  {row['파일']}", flush=True)
            results.append((row, result))
        return results

    # 사이트끼리는 동시에, 한 사이트 안에서는 하나씩 받는다
    with ThreadPoolExecutor(max_workers=max(len(by_host), 1)) as pool:
        results = [item for group in pool.map(run, by_host.values()) for item in group]
    failed = [(row, result) for row, result in results if result.startswith("실패")]
    print(f"\n새로 받음 {len(results) - len(failed)}개, 실패 {len(failed)}개")
    for row, result in failed:
        print(f"- {row['파일']}: {result}\n  직접 받을 곳: {row['URL']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
