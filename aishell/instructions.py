"""Recognize explicit, task-wide constraints in the user's instruction."""
from dataclasses import dataclass
import re


_QUOTED_TEXT = re.compile(
    r"""(?s:\x60{3}.*?\x60{3})|\x60[^\x60\r\n]*\x60|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』"""
    r"""|"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'"""
)
_CLAUSE = re.compile(r'[^,，。；;！!？?\r\n]+')
_READ_ONLY_CLAUSE = re.compile(
    r'(?:请\s*)?(?:(?:本次(?:任务)?|整个任务)\s*)?(?:全程\s*)?'
    r'(?:只读(?:模式)?|保持只读|(?:只|仅)(?:做|进行|允许)只读操作'
    r'|(?:请勿|不要|不得|禁止|不允许|别)\s*(?:(?:进行|执行|做)(?:任何|任意)写入(?:操作)?|'
    r'(?:创建(?:或|和|、)\s*)?(?:修改|写入|更改|改动)\s*(?:(?:任何|任意|所有)\s*)?'
    r'(?:文件(?:和目录|或目录)?|磁盘)))'
)
_READ_ONLY_PREFIX = re.compile(r'^(?:请\s*)?(?:(?:全程|本次任务)\s*)?(?:以只读模式|只读地)')


@dataclass(frozen=True)
class Instruction:
    read_only: bool
    query_text: str


def parse_instruction(requirement):
    # Mask quoted values without moving the offsets of punctuation or instructions.
    outside_quotes = _QUOTED_TEXT.sub(lambda match: '\ufffc' * len(match[0]), requirement)
    read_only = False
    remaining = []
    for clause in _CLAUSE.finditer(outside_quotes):
        text = clause[0].lstrip()
        if _READ_ONLY_CLAUSE.fullmatch(text.rstrip()):
            read_only = True
            continue
        start = clause.start()
        prefix = _READ_ONLY_PREFIX.match(text)
        if prefix:
            read_only = True
            start += len(clause[0]) - len(text) + prefix.end()
        value = requirement[start:clause.end()].strip()
        if value:
            remaining.append(value)
    # Feed only an unambiguous single remaining clause to the existing exact-query matcher.
    query_text = remaining[0] if read_only and len(remaining) == 1 else requirement
    return Instruction(read_only, query_text)
