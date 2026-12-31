#!/usr/bin/env bash
# src/total_rag_indexer/convert/vendor/hwp2hwpx-cli.jar 를 다시 만든다.
# hwp2hwpx 는 Maven 저장소에 올라와 있지 않아, 고정한 커밋의 소스를 받아 컴파일한다.
# 필요한 것: git, curl, uv (Java 는 jdk4py 가 제공)
set -euo pipefail

COMMIT=2d63dacf48ba934011d66870c7c74c669bba2d8e
HWPLIB=1.1.11
HWPXLIB=1.0.9
ECJ=3.40.0 # Eclipse 컴파일러. jdk4py 에는 javac 가 없어서 대신 쓴다

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
VENDOR="$ROOT/src/total_rag_indexer/convert/vendor"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
JAVA=$(cd "$ROOT" && uv run python -c "import jdk4py; print(jdk4py.JAVA)")
MAVEN=https://repo1.maven.org/maven2

cd "$WORK"
git init -q src
git -C src fetch -q --depth 1 https://github.com/neolord0/hwp2hwpx "$COMMIT"
git -C src checkout -q FETCH_HEAD
curl -sfLo hwplib.jar "$MAVEN/kr/dogfoot/hwplib/$HWPLIB/hwplib-$HWPLIB.jar"
curl -sfLo hwpxlib.jar "$MAVEN/kr/dogfoot/hwpxlib/$HWPXLIB/hwpxlib-$HWPXLIB.jar"
curl -sfLo ecj.jar "$MAVEN/org/eclipse/jdt/ecj/$ECJ/ecj-$ECJ.jar"

mkdir classes
"$JAVA" -jar ecj.jar -nowarn -encoding UTF-8 -source 8 -target 8 \
  -cp hwplib.jar:hwpxlib.jar -d classes src/src/main/java "$ROOT/java/hwp2hwpx-cli/Main.java"

# 세 라이브러리를 실행 파일 하나로 묶는다
python3 - "$VENDOR/hwp2hwpx-cli.jar" <<'PY'
import sys, zipfile
from pathlib import Path

with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as out:
    out.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nMain-Class: Main\n\n")
    for jar in ("hwplib.jar", "hwpxlib.jar"):
        with zipfile.ZipFile(jar) as z:
            for info in z.infolist():
                if not info.is_dir() and not info.filename.startswith("META-INF/"):
                    out.writestr(info.filename, z.read(info))
    for path in sorted(Path("classes").rglob("*.class")):
        out.write(path, path.relative_to("classes").as_posix())
PY

cp src/license.txt "$VENDOR/LICENSE-Apache-2.0.txt"
echo "${COMMIT:0:7}+hwplib-$HWPLIB+hwpxlib-$HWPXLIB" > "$VENDOR/VERSION"
cat > "$VENDOR/NOTICE.txt" <<TXT
hwp2hwpx-cli.jar 는 아래 오픈 소스를 묶어 만든 것입니다. 모두 Apache License 2.0 입니다.

- hwp2hwpx (커밋 $COMMIT) https://github.com/neolord0/hwp2hwpx
- hwplib $HWPLIB https://github.com/neolord0/hwplib (Apache POI 의 일부를 포함)
- hwpxlib $HWPXLIB https://github.com/neolord0/hwpxlib

본 제품은 한글과컴퓨터의 HWP 문서 파일(.hwp) 공개 문서를 참고하여 개발하였습니다.
TXT
