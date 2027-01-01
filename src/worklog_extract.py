"""只从履历原文取证。故障、尝试和有效措施分开保留，模糊结论不产生解决方案。"""
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Iterator

from src import error_code, ts_table
from src.worklog_xlsx import WorklogRow


def _norm(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


_EMPTY = re.compile(r"[-—/\\.、。0]*|n/?a|none|null|nil|无|正常|ok|没有|无问题|无故障|无异常|无报警|未发生故障", re.I)
_ROUTINE = re.compile(r"等(?:待)?气瓶|后勤|培训|例行|常规|日常|搬运|签到|备件(?:领用|借用)")
_NORMAL = re.compile(r"(?:无|没有|不再|未见|未发生|未出现)(?:任何)?(?:异常|故障|报警|报错|问题)")
_SYMPTOM = re.compile(r"报警|报错|故障|异常|失效|损坏|不良|无法|偏低|偏高|超限|超差|不稳定|漏气|故障码|宕机|"
                      r"(?<![a-z])(?:alarm|error|fault|failed|abnormal|ng)(?![a-z])", re.I)
_CODE = re.compile(r"(?<![A-Z0-9])(?:[A-Z]{2,5}-[0-9A-F]{2}(?:-[0-9A-F]{2})?|"
                   r"(?=[0-9A-F]{0,7}\d)[0-9A-F]{8}|[A-Z]{1,3}\d{3,6})(?![A-Z0-9])", re.I)
_SHORT_CODE = re.compile(r"(?:laser|报警码?|error|alarm|code|报错)\s*[:：#]?\s*(\d{4})(?!\d)", re.I)
_RESOLVED = re.compile(r"是|已?解决(?:了)?|已修复|已恢复|已处理完成|y(?:es)?|true|1|ok|resolved|solved", re.I)
_CLOSED = re.compile(r"closed?|已?关闭|已?闭环|结案", re.I)
_UNCERTAIN = re.compile(r"待|未知|未明|不明|不详|未查|未定|不清|不确定|未确认|未找到|未发现|找不到|未解决|"
                        r"疑|可能|推测|推定|暂|观察|[?？]|"
                        r"unknown|tbd|pending|suspect", re.I)
_ACTION = re.compile(r"更换|替换|换上|换掉|换新|复位|重置|重启|修复|维修|修理|重装|重插|插拔|接回|重接|"
                     r"重新(?:连接|安装|启动|插接|上电|配置)|"
                     r"调整|调节|调高|调低|校准|校正|设定|修改|清洁|清洗|清理|紧固|补焊|焊接|排气|加装|"
                     r"replace(?:d)?|swap(?:ped)?|reset|restart(?:ed)?|reboot(?:ed)?|reconnect(?:ed)?", re.I)
_FAILED = re.compile(r"无效|[无未]果|失败|不成功|不起(?:作用|效)|(?:未[能见]?|无法|不能|没(?:有)?)"
                     r"(?:解决|恢复|通过|消除|改善|排除|好转|生效|缓解|奏效|起效)|"
                     r"没(?:有)?用|仍|依旧|依然|还是|再次报警|复发|未好|反复|(?:问题|报警|异常|故障)还在|"
                     r"无(?:明显)?(?:改善|变化|好转|效果)|不正常|no (?:change|effect)|"
                     r"not (?:ok|resolved|fixed)|(?<![a-z])(?:ng|fail(?:ed)?)(?![a-z])", re.I)
_PLAN = re.compile(r"计划|准备|建议|预计|拟|待|明天|尝试|试着|测试中|排查中|暂时|临时|观察|可能|怀疑|疑似|"
                   r"未|没有|无法|不能|禁止|无需|不要|如果|考虑|需要|是否|[?？]|pending|plan to", re.I)
_VAGUE = re.compile(r"(?:已|已经)?(?:更换|替换|调整|维修|修理|修复)(?:了|完成|完毕|成功)?")
_SUCCESS = re.compile(r"恢复|解决|消除|通过|正常|成功|(?<![a-z])(?:ok|pass(?:ed)?|fixed|resolved)(?![a-z])", re.I)
_SPLIT = re.compile(r"[，,。；;\n！!]+|(?:最后|最终|随后|然后|改为|→)")


def _codes(text):
    screen = error_code.from_screen(text)
    if screen:
        return screen
    found = [m.upper() for m in _CODE.findall(text)] + _SHORT_CODE.findall(text)
    if re.fullmatch(r"\d{4}", text):
        found.append(text)
    return list(dict.fromkeys(found))


def _actions(text):
    """只留最后一个有实质操作的分句。其后有否定、计划或仍在观察则撤销。"""
    action, failed = "", []
    for clause in _SPLIT.split(text):
        clause = clause.strip()
        if not clause:
            continue
        if _FAILED.search(clause):
            if _ACTION.search(clause):
                failed.append(clause)
            elif action:
                failed.append(f"{action}，{clause}")
            action = ""
        elif _PLAN.search(_NORMAL.sub("", clause)) or _VAGUE.fullmatch(_norm(clause)):
            action = ""
        elif _ACTION.search(clause):
            action = clause
        elif _SYMPTOM.search(clause) and not (_SUCCESS.search(clause) or _NORMAL.search(clause)):
            action = ""
    return action, failed


def _fault(text, work):
    if _ROUTINE.search(text) and not _SYMPTOM.search(text) and not _codes(text):
        return "", []
    if not _EMPTY.fullmatch(_norm(text)) and not _NORMAL.search(text):
        return text, _codes(text)
    # 故障列为空时也识别作业描述里的报码。先看强特征，避免把备件号当作故障。
    for clause in _SPLIT.split(work):
        if _NORMAL.search(clause) or _ROUTINE.search(clause):
            continue
        codes = _codes(clause)
        if codes and (_SYMPTOM.search(clause) or _SHORT_CODE.search(clause)
                      or re.search(r"STG[-_ ]|F\d+\s+[0-9A-F]{8}", clause, re.I)
                      or _norm(clause) == _norm(codes[0])):
            return clause.strip(), codes
    for clause in _SPLIT.split(work):
        if (_SYMPTOM.search(clause) and not _NORMAL.search(clause) and not _ROUTINE.search(clause)
                and not _SUCCESS.search(clause) and not _FAILED.search(clause)
                and not re.fullmatch(r"(?:故障|异常|报警)(?:跟进|排查|处理)?", _norm(clause))):
            return clause.strip(), []
    return "", []


def _clear_cause(cause, fault):
    key = _norm(cause)
    return (key != _norm(fault) and not _EMPTY.fullmatch(key) and not _UNCERTAIN.search(cause)
            and not _RESOLVED.fullmatch(key) and not _CLOSED.fullmatch(key)
            and not any(key == _norm(code) for code in _codes(cause)))


@dataclass(frozen=True)
class Finding:
    model: str
    sn: str
    fault: str
    codes: list[str]
    process: str
    failed: list[str]
    parts: str
    cause: str
    solution: str
    status: str  # Open / Pending 仅作排查依据，Close 仍须经 #14 人工审核


def classify(row: WorklogRow) -> Finding | None:
    work = "\n".join(filter(None, (row.task, row.content, row.remarks)))
    fault, codes = _fault(row.fault, work)
    if not fault and (_ROUTINE.search(row.fault + work) or _NORMAL.search(row.fault)):
        return None
    action, failed = _actions("\n".join((row.content, row.remarks)))
    cause = row.cause.strip()
    verified = bool(_RESOLVED.fullmatch(_norm(row.resolved)) and _CLOSED.fullmatch(_norm(row.status))
                    and _clear_cause(cause, fault) and action)
    if not fault:
        # 未复述故障时要求操作后有明确恢复证据，不能拿前面「未解决」里的字样充数。
        if not verified:
            return None
        result = work[work.rindex(action):]
        if not (_SUCCESS.search(result) or _NORMAL.search(result)):
            return None
    status = "Close" if verified else ("Open" if _norm(row.status) == "open" else "Pending")
    return Finding(row.model, row.sn, fault, codes, work, failed, row.parts, cause,
                   action if verified else "", status)


@dataclass
class Record:
    doc: str
    sheet: str
    row: int
    fingerprint: str
    day: str
    finding: Finding
    locations: set[tuple[str, str]]


def _matches(a: Finding, b: Finding) -> bool:
    if a.codes and b.codes:
        long_a = {x for x in a.codes if len(x) > 4}
        long_b = {x for x in b.codes if len(x) > 4}
        if long_a and long_b:
            return bool(long_a & long_b)
        return bool(set(a.codes).intersection(b.codes))
    return bool(a.fault and _norm(a.fault) == _norm(b.fault))


def incidents(records: Iterable[Record]) -> Iterator[list[Record]]:
    """输入按同一客户、型号、SN 且日期升序。无复述的恢复行只接同表唯一的未结故障。"""
    active = []
    for record in records:
        f = record.finding
        try:
            day = date.fromisoformat(record.day)
        except ValueError:
            # 日期不明也保留独立的完整证据，但绝不据此跨日推断。
            if f.solution and f.fault:
                yield [record]
            continue
        active = [group for group in active
                  if (day - date.fromisoformat(group[-1].day)).days <= ts_table.OCC_GAP_DAYS]
        if f.fault:
            matches = [group for group in active if _matches(group[0].finding, f)]
        else:
            matches = [group for group in active if record.locations & group[-1].locations]
        if len(matches) == 1:
            group = matches[0]
            active.remove(group)
        elif f.fault:
            group = []
        else:
            continue
        group.append(record)
        if f.solution:
            yield group
        else:
            active.append(group)
