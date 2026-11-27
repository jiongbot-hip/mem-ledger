"""中文时间表达 → 日期窗口（2026-11-27）。

## 干什么

把问题里出现的时间说法（「上个月」「最近三天」「2025年6月」「去年冬天」）
解析成一个左闭右闭的日期窗口，供 `recall` 的时间臂筛选条目。

## 为什么自己写，不装库

本机记忆系统刻意零第三方依赖（见 `search.py` 开头：连 embedding 都不引）。
时间解析只用标准库 + 一张有序正则表就够了；装 `dateparser` 会让整个
`mem-api` 多一个 C 扩展依赖，而它能多认的东西（英文口语、时区）这里用不上。

## 认不出怎么办

返回 `None`，调用方当成「没提时间」，**绝不猜一个窗口**。
猜出来的窗口会把时间臂变成噪声源，比不启用更糟。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
            "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


@dataclass(frozen=True)
class Window:
    start: date
    end: date
    label: str

    def contains(self, d: date) -> bool:
        return self.start <= d <= self.end


def cn_num(s: str) -> int | None:
    """把「三」「十二」「二十三」「两」这类写法转成整数。认不出返回 None。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = CN_DIGIT.get(head, None) if head else 1
        ones = CN_DIGIT.get(tail, None) if tail else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(s) == 1 and s in CN_DIGIT:
        return CN_DIGIT[s]
    return None


def _month_range(y: int, m: int) -> tuple[date, date]:
    start = date(y, m, 1)
    end = date(y + (m == 12), 1 if m == 12 else m + 1, 1) - timedelta(days=1)
    return start, end


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    # 月末对齐：1 月 31 日减一个月落到 2 月 28 日
    dim = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28,
           31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, dim))


_YMD = re.compile(r"(?<!\d)(\d{4})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})\s*[日号]?")
_YM = re.compile(r"(?<!\d)(\d{4})\s*[年./-]\s*(\d{1,2})\s*月?")
_Y = re.compile(r"(?<!\d)(\d{4})\s*年")
_MD = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_M = re.compile(r"(?<!\d)(\d{1,2})\s*月")
_REL_DAYS = re.compile(r"(?:最近|近|过去|前)\s*([0-9一二两三四五六七八九十]+)\s*[天日]")
_REL_WEEKS = re.compile(r"(?:最近|近|过去|前)\s*([0-9一二两三四五六七八九十]+)\s*(?:周|个?星期|礼拜)")
_REL_MONTHS = re.compile(r"(?:最近|近|过去|前)\s*([0-9一二两三四五六七八九十]+)\s*个?月")
_REL_YEARS = re.compile(r"(?:最近|近|过去|前)\s*([0-9一二两三四五六七八九十]+)\s*年")
_SEASON = re.compile(r"(?:(\d{4})\s*年|(今年|本年|去年|上年|前年|明年))?\s*"
                     r"(春|夏|秋|冬)(?:季|天)?")
_HALF = re.compile(r"(?:(\d{4})\s*年)?\s*(上|下)半年")
_QUARTER = re.compile(r"(?:(\d{4})\s*年)?\s*(?:第)?\s*([1-4一二三四])\s*(?:季度|季度|季|Q)")
_QUARTER_Q = re.compile(r"(?<!\d)(?:(\d{4})\s*年?\s*)?Q([1-4])(?!\d)", re.I)

_FIXED = {
    "今天": 0, "今日": 0, "当天": 0,
    "昨天": -1, "昨日": -1, "前天": -2,
    "明天": 1, "明日": 1, "后天": 2,
}
_REL_YEAR_WORD = re.compile(r"(今年|本年|去年|上年|前年|明年)(?!\s*[春夏秋冬])")
_REL_Y_MD = re.compile(
    r"(今年|本年|去年|上年|前年|明年)\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*[日号])?")
_REL_MONTH_WORD = re.compile(r"(本月|这个月|当月|上个月|上月|下个月|下月)")
_REL_WEEK_WORD = re.compile(r"(本周|这周|这一周|上周|上个星期|上星期|下个星期|下周)")


def _year_of(word: str, y0: int) -> int:
    return {"今年": y0, "本年": y0, "去年": y0 - 1, "上年": y0 - 1,
            "前年": y0 - 2, "明年": y0 + 1}[word]


def _week_range(today: date, offset: int = 0) -> tuple[date, date]:
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=offset)
    return monday, monday + timedelta(days=6)


def parse(s: str, today: date | None = None) -> Window | None:
    """解析一段文字里的时间说法。多个说法同时出现时取**第一个**认出的。

    取舍理由：问句「去年 12 月」里「去年」和「12月」指向同一个窗口；
    真正冲突的写法（「去年 3 月到 5 月」）本函数不处理，返回「去年 3 月」那一小段，
    调用方看到 `label` 就知道它只截了一段。
    """
    if not s:
        return None
    today = today or date.today()
    y0, m0 = today.year, today.month

    for word, delta in _FIXED.items():
        if word in s:
            d = today + timedelta(days=delta)
            return Window(d, d, word)

    m = _REL_Y_MD.search(s)
    if m:
        y, mo = _year_of(m.group(1), y0), int(m.group(2))
        if 1 <= mo <= 12:
            if m.group(3):
                try:
                    d = date(y, mo, int(m.group(3)))
                except ValueError:
                    return None
                return Window(d, d, m.group(0).strip())
            start, end = _month_range(y, mo)
            return Window(start, end, m.group(0).strip())

    m = _REL_YEAR_WORD.search(s)
    if m:
        y = _year_of(m.group(1), y0)
        return Window(date(y, 1, 1), date(y, 12, 31), m.group(1))

    m = _REL_WEEK_WORD.search(s)
    if m:
        off = -1 if m.group(1) in ("上周", "上个星期", "上星期") else (
            1 if m.group(1) in ("下周", "下个星期") else 0)
        start, end = _week_range(today, off)
        return Window(start, end, m.group(1))

    m = _REL_MONTH_WORD.search(s)
    if m:
        w = m.group(1)
        off = -1 if w in ("上个月", "上月") else (1 if w in ("下个月", "下月") else 0)
        y, mo = today.year, today.month + off
        if mo < 1:
            y, mo = y - 1, 12
        elif mo > 12:
            y, mo = y + 1, 1
        start, end = _month_range(y, mo)
        return Window(start, end, w)

    m = _YMD.search(s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
        return Window(d, d, m.group(0).strip())

    m = _REL_DAYS.search(s)
    if m:
        n = cn_num(m.group(1))
        if n and n > 0:
            return Window(today - timedelta(days=n - 1), today, m.group(0).strip())
    m = _REL_WEEKS.search(s)
    if m:
        n = cn_num(m.group(1))
        if n and n > 0:
            return Window(today - timedelta(days=7 * n - 1), today, m.group(0).strip())
    m = _REL_MONTHS.search(s)
    if m:
        n = cn_num(m.group(1))
        if n and n > 0:
            return Window(_add_months(today, -n) + timedelta(days=1), today,
                          m.group(0).strip())
    m = _REL_YEARS.search(s)
    if m:
        n = cn_num(m.group(1))
        if n and n > 0:
            try:
                start = date(today.year - n, today.month, today.day) + timedelta(days=1)
            except ValueError:           # 2 月 29 日
                start = date(today.year - n, 3, 1)
            return Window(start, today, m.group(0).strip())

    m = _HALF.search(s)
    if m:
        y = int(m.group(1)) if m.group(1) else y0
        if y > today.year:
            y = y0
        if m.group(2) == "上":
            return Window(date(y, 1, 1), date(y, 6, 30), f"{y} 年上半年")
        return Window(date(y, 7, 1), date(y, 12, 31), f"{y} 年下半年")

    m = _QUARTER_Q.search(s) or _QUARTER.search(s)
    if m:
        y = int(m.group(1)) if m.group(1) else y0
        q = cn_num(m.group(2))
        if q and 1 <= q <= 4:
            sm = 3 * (q - 1) + 1
            start, end = _month_range(y, sm)
            end = _month_range(y, sm + 2)[1]
            return Window(start, end, f"{y} 年第 {q} 季度")

    m = _SEASON.search(s)
    if m:
        has_year = bool(m.group(1) or m.group(2))
        if m.group(1):
            y = int(m.group(1))
        elif m.group(2):
            y = _year_of(m.group(2), y0)
        else:
            y = y0
        season = m.group(3)
        ranges = {"春": (3, 5), "夏": (6, 8), "秋": (9, 11), "冬": (12, 2)}
        sm, em = ranges[season]
        sy = y
        if season == "冬":
            # 没说年份且今年冬天还没开始（12-01 在未来）→ 取上一个冬天。
            # 冬天跨年，end 必须落在 start 的次年 2 月，不能跟着往前推一年。
            if not has_year and date(y, 12, 1) > today:
                sy = y - 1
            start = date(sy, 12, 1)
            end = _month_range(sy + 1, 2)[1]
        else:
            start, _ = _month_range(y, sm)
            end = _month_range(y, em)[1]
        return Window(start, end, f"{sy if season == '冬' else y} 年{season}季")

    m = _YM.search(s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            start, end = _month_range(y, mo)
            return Window(start, end, f"{y}-{mo:02d}")
    m = _Y.search(s)
    if m:
        y = int(m.group(1))
        return Window(date(y, 1, 1), date(y, 12, 31), f"{y} 年")
    m = _MD.search(s)
    if m:
        try:
            d = date(y0, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        return Window(d, d, m.group(0).strip())
    m = _M.search(s)
    if m:
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            start, end = _month_range(y0, mo)
            return Window(start, end, f"{y0}-{mo:02d}")
    return None


def parse_day(s: str) -> date | None:
    """单条记录上的日期 → date。认不出返回 None，不做时区/格式猜测。"""
    s = str(s or "").strip()
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def doc_day(c: dict) -> date | None:
    """条目「算哪天」：先看事实自称的 valid_from，再看构建进账本的 captured_at。

    用于新鲜度这类「这条记录离现在多久」的判断。与 `search.fmt()` 的显示口径一致。
    """
    return parse_day(c.get("valid_from") or "") or parse_day(c.get("captured_at") or "")


def event_day(c: dict) -> date | None:
    """事实自述的发生/生效日。**只用 valid_from，不回退 captured_at**。

    时间臂问的是「这件事发生/成立在什么时候」。`captured_at` 是「哪天被收进账本」，
    两者不是一回事：本机 1871 条没有 valid_from，它们今天被重建，captured_at
    全是今天——拿它填时间窗，会让「2026 年 11 月」匹配到一批讲 2024 年旧事的条目。
    不知道就不进时间臂，而不是猜一个日期。
    """
    return parse_day(c.get("valid_from") or "")


def describe(w: Window) -> str:
    return f"{w.label}（{w.start.isoformat()} ~ {w.end.isoformat()}）"
