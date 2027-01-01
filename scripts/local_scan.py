"""在 Mac 上扫描设备技术资料，只读取普通文档，不跟随目录或文件软链接。"""
import hashlib
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path


SUFFIXES = {".md", ".txt", ".pdf", ".doc", ".docx", ".xls", ".xlsx"}
DLP_HEADER = bytes.fromhex("e0a891e7d8f205ac0002000000100000")
HISTORY_DIR = "_历史版本"

# 与 sync_kwiki 的跳过规则保持一致。独立扫描端不需要加载服务端依赖或配置。
_DUPLICATES = re.compile(
    r"^S207DS307E Electrical Circuit Diagram (?:Rev\. 1\.0 \(Volume \d ?of 5\)|Vol\. ?[1-5])(?!-已融合)"
    r"|^S307E-RF-ELCIRC-R10-B1-\d",
    re.I,
)


def _excluded(name):
    key = name.casefold()
    return (not name or name.startswith((".", "~$")) or "\\" in name or any(ord(c) < 32 for c in name)
            or any(word in key for word in ("密码", "私钥", "口令", "密钥", "凭据", "身份证", "通讯录",
                                            "password", "credentials", "secret", "token"))
            or "［driver］" in key or "[driver]" in key
            or key in {HISTORY_DIR, "driver", "drivers", "驱动", "驱动程序"})


def _document(name):
    path = Path(name)
    return (path.suffix.lower() in SUFFIXES and path.stem != "SE306(FSE &Training+Manual)"
            and not _DUPLICATES.match(name))


def valid_rel(rel) -> bool:
    """扫描端和接收端共同允许的 POSIX 相对文档路径。"""
    if not isinstance(rel, str):
        return False
    parts = rel.split("/")
    return not any(_excluded(part) for part in parts) and _document(parts[-1])


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


class _EncryptedFile(OSError):
    """扫描时静默跳过，按旧清单重新打开时拒绝读取。"""


@contextmanager
def _source(parent, name, size):
    # 逐层打开，不给「检查后被换成软链接」留下机会。O_NONBLOCK 避免卡在 FIFO。
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise OSError(f"不是普通文件或大小已变化：{name}")
        # 即使缓存命中，也只预读 16 字节验头，不改变文件指针。
        if os.pread(fd, len(DLP_HEADER), 0) == DLP_HEADER:
            raise _EncryptedFile("跳过 DLP 加密文件")
        stamp = _stamp(info)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream, stamp
        if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != stamp:
            raise OSError("读取期间文件已变化")
    finally:
        os.close(fd)


@contextmanager
def open_source(root: Path, item: dict):
    """按扫描清单重新打开文件，读取中变更则在退出上下文时报错。"""
    if HISTORY_DIR in Path(root).absolute().parts or not valid_rel(item["rel"]):
        raise ValueError(f"无效的相对路径：{item['rel']}")
    parts = item["rel"].split("/")
    with ExitStack() as stack:
        parent = stack.enter_context(_directory(root))
        for part in parts[:-1]:
            parent = stack.enter_context(_directory(part, parent))
        with _source(parent, parts[-1], item["size"]) as (stream, _):
            yield stream


def _stamp(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _digest(stream):
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _iter_files(root, errors, *, suffix=None, cache=None, rehash=False):
    """共用遍历和保护；只在传入缓存的通用同步流程中计算整文件指纹。"""
    if HISTORY_DIR in Path(root).absolute().parts:
        return

    def visit(folder, prefix):
        for name in sorted(os.listdir(folder)):
            if _excluded(name):
                continue
            rel = prefix + name
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    with _directory(name, folder) as child:
                        yield from visit(child, rel + "/")
                    continue
                if not stat.S_ISREG(info.st_mode) or not _document(name):
                    continue
                if suffix and Path(name).suffix.lower() != suffix:
                    continue
                if not info.st_size:
                    raise OSError("空文件，暂缓处理")
                item = {"rel": rel, "size": info.st_size}
                with _source(folder, name, info.st_size) as (stream, stamp):
                    if stamp != _stamp(info):
                        raise OSError("扫描后文件已变化")
                    if cache is not None:
                        old = cache.get(rel)
                        sha = old.get("sha") if isinstance(old, dict) and old.get("stamp") == stamp else None
                        if rehash or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
                            sha = _digest(stream)
                        item["sha"] = sha
                yield item, stamp
            except _EncryptedFile:
                continue
            except OSError as exc:
                errors.append(f"{rel}：{exc}")

    with _directory(root) as folder:
        yield from visit(folder, "")


def iter_xlsx(root: Path, errors: list[str]):
    """逐份返回履历候选文件的 rel 和 size，跳过整文件哈希，避免读取图片。"""
    for item, _ in _iter_files(root, errors, suffix=".xlsx"):
        yield item


def scan(root: Path, cache: dict, *, rehash: bool = False):
    """返回完整清单、下轮可复用的指纹缓存和错误。未出现在清单中不代表应删除。"""
    items, next_cache, errors = [], {}, []
    for item, stamp in _iter_files(root, errors, cache=cache, rehash=rehash):
        items.append(item)
        next_cache[item["rel"]] = {"stamp": stamp, "sha": item["sha"]}
    items.sort(key=lambda item: item["rel"])
    return items, next_cache, errors
