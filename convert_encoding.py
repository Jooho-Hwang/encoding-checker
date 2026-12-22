#!/usr/bin/env python3

import codecs
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from pathlib import Path


# UTF-32 LE와 UTF-16 LE의 시작 바이트가 같으므로 긴 BOM부터 확인
BOMS = {
    codecs.BOM_UTF32_LE: ("UTF-32 LE", "utf-32-le"),
    codecs.BOM_UTF32_BE: ("UTF-32 BE", "utf-32-be"),
    codecs.BOM_UTF16_LE: ("UTF-16 LE", "utf-16-le"),
    codecs.BOM_UTF16_BE: ("UTF-16 BE", "utf-16-be"),
    codecs.BOM_UTF8: ("UTF-8 BOM", "utf-8"),
}


# Windows 정션과 심볼릭 링크는 따라가지 않음
def is_link(info):
    reparse = os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


# 실행 인수와 탐색 시작 경로 확인
def get_root():
    if len(sys.argv) != 2:
        sys.exit(f"Usage: python {Path(__file__).name} <directory>")

    root = Path(os.path.abspath(sys.argv[1]))
    try:
        if not root.is_dir():
            sys.exit(f"Not a directory: {root}")
        for part in (root, *root.parents):
            if part.name.lower() == ".git" or is_link(part.lstat()):
                sys.exit(f"Excluded path: {part}")
    except OSError as error:
        sys.exit(str(error))

    return root


# 확장자에 관계없이 일반 파일만 탐색하고 접근 오류는 개별 기록
def iter_files(root, errors):
    pending = [root]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.name.lower() == ".git":
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        errors.append(error)
                        continue
                    if is_link(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        yield Path(entry.path)
        except OSError as error:
            errors.append(error)


# 조합형 한글은 EUC-KR로 먼저 확인하고 원본 바이트가 복원되는 경우만 허용
def decode_korean(raw):
    for codec in ("euc-kr", "cp949"):
        try:
            text = raw.decode(codec)
            if text.encode(codec) != raw:
                continue
            if codec == "euc-kr" and re.search(r"[가-힣]", text):
                return text

            # CP949 확장 글자만으로는 타 인코딩과 구분하기 어려우므로 보류
            if codec == "cp949" and any(
                "가" <= char <= "힣" and len(char.encode("euc-kr")) == 2 for char in text
            ):
                return text
        except UnicodeError:
            continue
    return None


# BOM을 우선하고 잘못된 BOM이나 중복된 BOM은 보류
def decode_text(raw):
    if not raw:
        return "empty", None

    bom = next((prefix for prefix in BOMS if raw.startswith(prefix)), b"")
    if bom:
        label, codec = BOMS[bom]
    elif b"\x00" in raw or raw.startswith((b"%PDF-", b"GIF87a", b"GIF89a", b"PK\x03\x04")):
        return "binary", None
    else:
        label = "ASCII" if raw.isascii() else "UTF-8"
        codec = "utf-8"

    # BOM이 없는 파일에서 UTF-8 검사가 실패한 경우에만 한국어 인코딩 확인
    try:
        text = raw[len(bom):].decode(codec)
    except UnicodeDecodeError:
        if bom:
            return "unknown", None
        text = decode_korean(raw)
        if text is None:
            return "unknown", None
        label = "CP949/EUC-KR"

    if text.startswith("\ufeff"):
        return "unknown", None
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]", text):
        return "binary", None
    return label, text


# 큰 바이너리 파일은 앞부분만 읽고 제외
def read_file(path):
    with path.open("rb") as stream:
        head = stream.read(8192)
        if b"\x00" in head and not head.startswith(tuple(BOMS)):
            return head, "binary", None
        raw = head + stream.read()
    return raw, *decode_text(raw)


# Python과 XML의 인코딩 선언을 확인하되 선언 자체는 변경하지 않음
def conflicting_encoding(text):
    match = re.match(r"""<\?xml\s+[^?]*?\bencoding\s*=\s*["']([\w.-]+)["']""", text)
    if not match:
        for line in re.split(r"\r\n?|\n", text, maxsplit=2)[:2]:
            if line.strip() and not line.lstrip().startswith("#"):
                break
            if match := re.match(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", line):
                break

    if match and match.group(1).lower().replace("_", "-") not in {"utf-8", "utf8", "utf-8-sig"}:
        return match.group(1)
    return None


# 같은 디렉터리에서 쓰기와 권한 설정을 마친 뒤 원본 교체
def save_file(path, original, data):
    if not original.st_mode & 0o222:
        raise PermissionError(f"Read-only file: {path}")

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".encoding-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

        temporary.chmod(stat.S_IMODE(original.st_mode))

        # 변환 중 다른 프로그램이 수정한 파일은 덮어쓰지 않음
        current = path.lstat()
        if (
            not os.path.samestat(original, current)
            or original.st_size != current.st_size
            or original.st_mtime_ns != current.st_mtime_ns
            or original.st_mode != current.st_mode
            or original.st_nlink != current.st_nlink
        ):
            raise OSError(f"File changed during conversion: {path}")

        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


# 탐색 후 링크나 특수 파일로 바뀐 항목은 집계에서 제외
def convert_file(path):
    original = path.lstat()
    if is_link(original) or not stat.S_ISREG(original.st_mode):
        return None

    # 인코딩을 알 수 없거나 선언과 충돌하면 원본 유지
    raw, encoding, text = read_file(path)
    if text is None:
        return "skipped", encoding
    if declared := conflicting_encoding(text):
        return "skipped", f"declared {declared}"

    # 마지막 개행 유무를 유지하면서 UTF-8과 LF로 통일
    data = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    if data == raw:
        return "unchanged", encoding
    if original.st_nlink > 1:
        return "skipped", "multiple hard links"

    save_file(path, original, data)
    return "converted", f"{encoding} -> UTF-8, LF"


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    root = get_root()
    errors = []
    counts = Counter()
    print(f"Converting: {root} (UTF-8, LF)")

    # 파일별 변환 결과 집계
    for path in iter_files(root, errors):
        try:
            result = convert_file(path)
            if result is not None:
                status, reason = result
                counts[status] += 1
                print(f"{path.relative_to(root)} : {status} ({reason})")
        except OSError as error:
            errors.append(error)

    # 접근 및 저장 실패 내역과 처리 통계 출력
    for error in errors:
        print(f"Failed: {error}", file=sys.stderr)
    print(f"\nConverted: {counts['converted']}")
    print(f"Unchanged: {counts['unchanged']}")
    print(f"Skipped: {counts['skipped']}")
    print(f"Failed: {len(errors)}")
    sys.exit(1 if errors else 0)
