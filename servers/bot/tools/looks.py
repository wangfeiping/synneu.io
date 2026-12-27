"""常用图标的外观：视觉模型常常不知道图标叫什么（实测找“访达图标”会点到下载文件夹），补上外观就能找对。

只在看图时用，给用户看的仍是原来的名称。每一条都要用真实截图测过再加；图标换了样子要跟着改。
“|”后面是点击前核对用的说法：核对时只看得到放大的局部，“左边”“第一行”这样的位置没法判断。
“=”开头的整句替换：名称留在里面反而会找错（实测“访达图标（蓝白两色的笑脸）”仍会点到下载文件夹）。
"""
from __future__ import annotations

import re
import time

# (目标里要有的上下文, 名称, 外观)
_DOCK, _MENU, _NUM = r"程序坞|dock|图标", r"菜单栏", r"numbers|表格"
LOOKS = [tuple(re.compile(p, re.I) for p in row[:2]) + (row[2],) for row in (
    (_DOCK, r"访达|finder", "=程序坞最左边的蓝白笑脸图标"),
    (_DOCK, r"下载", "=程序坞右边的蓝色文件夹图标"),
    (_DOCK, r"numbers|表格", "深色底，绿色的柱状图"),
    (_MENU, r"控制中心", "=屏幕右上角日期“{date}”左边紧挨着的小图标"),
    (_NUM, r"插入图表|图表按钮|图表图标", "=Numbers 窗口顶部工具栏里的饼图形状图标"),
    (_NUM, r"插入表格|表格按钮|表格图标", "=Numbers 窗口顶部工具栏里的网格表格图标"),
    (_NUM, r"添加工作表|新建工作表|加工作表", "=“工作表 1”标签左边的小加号|加号"),
    (_NUM, r"共享按钮|分享按钮", "=Numbers 窗口顶部的共享图标（方框里向上的箭头）"),
    (_NUM, r"格式按钮|格式图标", "=Numbers 窗口右上角的刷子图标"),
    (_NUM, r"柱状图|柱形图", "=图表列表第一行最左边的彩色竖柱子图标|竖着的柱状图图标"),
    (_NUM, r"条形图", "=图表列表第一行中间的彩色横条图标|横着的条形图图标"),
    (_NUM, r"饼图", "=图表列表第一行最右边的彩色圆饼图标|圆形的饼图图标"),
    (_NUM, r"折线图", "=图表列表最后一行最左边的交叉折线图标|折线图图标"),
)]
_CELL = re.compile(r"(?<![A-Za-z])([A-Za-z]{1,2})\s*(\d{1,3})\s*(?:单元格|格子|格)|单元格\s*([A-Za-z]{1,2})\s*(\d{1,3})(?!\d)")


def cell(target: str) -> tuple[str, str] | None:
    """“Numbers 的 B3 单元格” → ("B", "3")。"""
    m = _CELL.search(target)
    return ((m[1] or m[3]).upper(), m[2] or m[4]) if m else None


def cells_in(text: str) -> list[tuple[str, str]]:
    """“a11 b9 数据格” → [("A", "11"), ("B", "9")]。"""
    return [(c.upper(), r) for c, r in re.findall(r"(?<![A-Za-z])([A-Za-z]{1,2})\s*(\d{1,3})(?!\d)", text)]


# 列表里的第几个：搜索结果最前面常是广告，不说清楚就会点开广告
NTH = re.compile(r"第[一二三四五六七八九十\d]+(个|首|条|部).*(视频|歌|音乐|播放列表|结果|链接|缩略图)|(视频|歌|音乐|播放列表|结果|链接).*第[一二三四五六七八九十\d]+(个|首|条|部)")


def describe(target: str, check: bool = False) -> str:
    """看图时用的说法：认得的图标换成或补上外观。check：点击前核对用。"""
    for where, name, look in LOOKS:
        if where.search(target) and name.search(target):
            find, _, near = look.partition("|")
            if check and near:
                return near
            if find.startswith("="):
                t = time.localtime()
                return find[1:].format(date=f"{t.tm_mon}月{t.tm_mday}日")
            return f"{target}（{find}）"
    if NTH.search(target) and not re.search("广告|赞助", target):
        return f"{target}（标着“广告”“赞助商广告”的不算，要后面不是广告的那个）"
    return target
