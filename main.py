import argparse
import re
from collections import defaultdict
from functools import lru_cache

import music21

from PIL import Image, ImageDraw, ImageFont, features

import freetype

# --------------------------------- 全局布局 ---------------------------------

LINE_SPACING = 12          # 相邻两条线的间距
LINE_COUNT = 7

CANVAS_WIDTH = 1600        # 画布宽度，超出后自动换行
MARGIN_LEFT = 60
MARGIN_RIGHT = 40
TITLE_HEIGHT = 40

PIXELS_PER_BEAT = 80       # 一拍的基本宽度
MIN_NOTE_GAP = 28          # 相邻两个音的最小间距，避免短音符挤在一起
MEASURE_PADDING = 10       # 小节线与第一个音之间的留白
TIME_SIGNATURE_WIDTH = 22

KEY_LABEL_HEIGHT = 22      # 每行谱表上方留给调号文字的高度
NAME_LABEL_HEIGHT = 12     # 每行音名文字的高度
STAFF_GAP = 14             # 高音谱与低音谱之间的留白
SYSTEM_GAP = 30            # 两行谱之间的留白

NOTE_FONT_SIZE = 45
SYMBOL_FONT_SIZE = 40      # 休止符、变音记号
HEAD_WIDTH = 14            # 符头宽度
STEM_HEIGHT = 40           # 符干高出符头中心的高度
ACCIDENTAL_WIDTH = 12      # 一列变音记号的宽度

# 注意：必须用 Bravura.otf，不能用 BravuraText.otf。
# Bravura 的音符中心就在基线上（y=0），按基线对齐即可落在线上；
# BravuraText 是给正文排版用的，字形整体上移了 0.4 个字号，
# 按基线对齐会让所有音符偏高一条线以上。
musicFontPath = "assets/bravura-bravura-1.392/redist/otf/Bravura.otf"


# --------------------------------- 字形 ---------------------------------

# 时值类型 -> (带符干符尾的完整音符, 单独的符头)
NOTE_GLYPHS = {
    "breve": ("\uE1D0", "\uE0A0"),
    "whole": ("\uE1D2", "\uE0A2"),
    "half": ("\uE1D3", "\uE0A3"),
    "quarter": ("\uE1D5", "\uE0A4"),
    "eighth": ("\uE1D7", "\uE0A4"),
    "16th": ("\uE1D9", "\uE0A4"),
    "32nd": ("\uE1DB", "\uE0A4"),
    "64th": ("\uE1DD", "\uE0A4"),
    "128th": ("\uE1DF", "\uE0A4"),
}

REST_GLYPHS = {
    "breve": "\uE4E2",
    "whole": "\uE4E3",
    "half": "\uE4E4",
    "quarter": "\uE4E5",
    "eighth": "\uE4E6",
    "16th": "\uE4E7",
    "32nd": "\uE4E8",
    "64th": "\uE4E9",
    "128th": "\uE4EA",
}

ACCIDENTAL_GLYPHS = {
    1: "\uE262",   # 升
    -1: "\uE260",  # 降
    2: "\uE263",   # 重升
    -2: "\uE264",  # 重降
}
NATURAL_GLYPH = "\uE261"


@lru_cache(maxsize=None)
def render_glyph_to_image(font_path, char_code, font_size):
    """
    使用 FreeType 渲染一个字符为 PIL Image（RGBA，黑色字，透明背景）。
    返回 (image, bearing_x, bearing_y)：位图左上角相对于字形原点的偏移，
    bearing_y 是基线到位图顶部的距离（向上为正）。
    """
    face = freetype.Face(font_path)
    face.set_char_size(font_size * 64)
    face.load_char(char_code, freetype.FT_LOAD_RENDER)

    glyph = face.glyph
    bitmap = glyph.bitmap
    width, height, pitch = bitmap.width, bitmap.rows, bitmap.pitch
    buffer_data = bytes(bitmap.buffer)

    # pitch（行步长）可能大于 width，逐行去除填充字节
    if pitch != width:
        buffer_data = b"".join(
            buffer_data[row * pitch:row * pitch + width] for row in range(height)
        )

    # FreeType 的 buffer 直接就是 Alpha 掩码
    alpha = Image.frombytes("L", (width, height), buffer_data)
    image = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    image.putalpha(alpha)
    return image, glyph.bitmap_left, glyph.bitmap_top


def paste_glyph(canvas, char_code, x, y, font_size):
    """把字形的原点（基线左端）对齐到 (x, y)。"""
    image, bearing_x, bearing_y = render_glyph_to_image(
        musicFontPath, char_code, font_size
    )
    canvas.paste(image, (round(x) + bearing_x, round(y) - bearing_y), image)


def get_duration_type(el):
    """返回 NOTE_GLYPHS 里的时值类型；music21 给不出单一类型时按时值长度取近似。"""
    if el.duration.type in NOTE_GLYPHS:
        return el.duration.type
    for name, length in (
        ("breve", 8), ("whole", 4), ("half", 2), ("quarter", 1),
        ("eighth", 0.5), ("16th", 0.25), ("32nd", 0.125), ("64th", 0.0625),
    ):
        if el.quarterLength >= length:
            return name
    return "128th"


# --------------------------------- 谱表配置 ---------------------------------

class StaffConfig:
    def __init__(self, base_midi, name):
        self.base_midi = base_midi  # 第一线（最下线）的 MIDI 编号
        self.name = name


# 高音谱：第一线 = C4 (60)
TREBLE = StaffConfig(60, "高音")
# 低音谱：第一线 = C3 (48)
BASS = StaffConfig(48, "低音")

SOLFEGE = ("do", "re", "mi", "fa", "so", "la", "si")


def get_line_offset_from_pitch(note_step, note_octave, base_midi) -> int:
    """
    根据音名字母和八度计算线位偏移。

    用音名而不是 MIDI 编号，因为 MIDI 无法区分同音异名（如 G#3 和 Ab3）。

    Returns:
        line_offset: 整数。0 = 第一线（do），正数 = 向上，负数 = 向下加线。
    """
    NOTE_TO_LINE = {'C': 0, 'D': 1, 'E': 2, 'F': 3, 'G': 4, 'A': 5, 'B': 6}
    base_octave = (base_midi // 12) - 1  # MIDI 60 → C4 (octave 4)
    return NOTE_TO_LINE[note_step] + (note_octave - base_octave) * 7


class Staff:
    """一个声部的全部音符，按起始时间分组。"""

    def __init__(self, config, part):
        self.config = config
        self.events = defaultdict(list)
        for el in part.flatten().notesAndRests:
            if el.isRest or el.isNote or (
                el.isChord and not isinstance(el, music21.harmony.Harmony)
            ):
                self.events[el.offset].append(el)

    def line_offset(self, pitch):
        return get_line_offset_from_pitch(
            pitch.step, pitch.octave, self.config.base_midi
        )

    def pitches_at(self, onset):
        """该时刻的所有音高，从高到低，去重。"""
        found = {
            p.nameWithOctave: p
            for el in self.events.get(onset, []) if not el.isRest
            for p in el.pitches
        }
        return sorted(
            found.values(), key=lambda p: (self.line_offset(p), p.ps), reverse=True
        )

    def accidentals_at(self, onset):
        """
        返回 [(线位, 字形, 列号)]。变音记号比线间距高，
        上下相邻的记号要错开成多列，列号 0 最靠近符头。
        """
        result = []
        column_bottoms = []
        for pitch in self.pitches_at(onset):
            acc = pitch.accidental
            if acc is None:
                continue
            char = NATURAL_GLYPH if acc.name == "natural" else ACCIDENTAL_GLYPHS.get(acc.alter)
            if char is None:
                continue
            offset = self.line_offset(pitch)
            for column, bottom in enumerate(column_bottoms):
                if bottom - offset >= 3:
                    column_bottoms[column] = offset
                    break
            else:
                column = len(column_bottoms)
                column_bottoms.append(offset)
            result.append((offset, char, column))
        return result

    def accidental_width(self, onset):
        columns = [column for _, _, column in self.accidentals_at(onset)]
        return (max(columns) + 1) * ACCIDENTAL_WIDTH if columns else 0


# --------------------------------- 横向布局 ---------------------------------

class MeasureLayout:
    """一个小节的横向布局，所有 x 都相对于小节线。高低音谱共用，保证左右手对齐。"""

    def __init__(self, start, end, staves, time_signatures):
        self.start = start
        self.end = end
        self.x = 0          # 小节线的绝对位置，换行后才确定
        self.scale = 1.0
        self.time_signature = next(
            (ts for offset, ts in time_signatures if start <= offset < end), None
        )

        onsets = sorted({
            onset for staff in staves for onset in staff.events if start <= onset < end
        })
        self.note_x = {}
        x = MEASURE_PADDING
        if self.time_signature is not None:
            x += TIME_SIGNATURE_WIDTH

        previous = None
        for onset in onsets:
            left = max(staff.accidental_width(onset) for staff in staves)
            if previous is None:
                x += float(onset - start) * PIXELS_PER_BEAT + left
            else:
                x += max(
                    MIN_NOTE_GAP,
                    float(onset - previous) * PIXELS_PER_BEAT,
                    HEAD_WIDTH + 6 + left,
                )
            self.note_x[onset] = x
            previous = onset

        last = start if previous is None else previous
        self.width = x + max(MIN_NOTE_GAP, float(end - last) * PIXELS_PER_BEAT)

    def x_of(self, onset):
        return self.x + self.note_x[onset] * self.scale


def build_measures(staves, parts, time_signatures):
    end_time = max(
        (el.offset + el.quarterLength
         for staff in staves for els in staff.events.values() for el in els),
        default=4.0,
    )
    starts = sorted({
        m.offset for part in parts
        for m in part.getElementsByClass(music21.stream.Measure)
        if m.offset < end_time
    }) or [0.0]
    return [
        MeasureLayout(start, end, staves, time_signatures)
        for start, end in zip(starts, starts[1:] + [end_time])
    ]


def break_into_systems(measures):
    """按画布宽度把小节分成多行，并把除最后一行外的每行拉伸到同宽。"""
    available = CANVAS_WIDTH - MARGIN_LEFT - MARGIN_RIGHT
    systems = []
    used = 0
    for measure in measures:
        if not systems or used + measure.width > available:
            systems.append([])
            used = 0
        systems[-1].append(measure)
        used += measure.width

    for system in systems:
        natural = sum(m.width for m in system)
        scale = max(1.0, available / natural) if system is not systems[-1] else 1.0
        x = MARGIN_LEFT
        for measure in system:
            measure.x = x
            measure.scale = scale
            measure.width *= scale
            x += measure.width
    return systems


# --------------------------------- 绘制函数 ---------------------------------

def draw_note(canvas, draw, staff, el, x, staff_y):
    """绘制单音或和弦：最高音用完整音符，其余的音画符头并用符干连起来。"""
    offsets = sorted({staff.line_offset(p) for p in el.pitches})
    note_glyph, head_glyph = NOTE_GLYPHS[get_duration_type(el)]

    # 加线：从谱表边缘到音符之间，每个自然音级一条短线
    for line in list(range(LINE_COUNT, offsets[-1] + 1)) + list(range(offsets[0], 0)):
        y = staff_y - line * LINE_SPACING
        draw.line((x - 4, y, x + HEAD_WIDTH + 4, y), fill="black", width=1)

    top_y = staff_y - offsets[-1] * LINE_SPACING
    paste_glyph(canvas, note_glyph, x, top_y, NOTE_FONT_SIZE)
    for offset in offsets[:-1]:
        paste_glyph(canvas, head_glyph, x, staff_y - offset * LINE_SPACING, NOTE_FONT_SIZE)
    if len(offsets) > 1 and get_duration_type(el) not in ("whole", "breve"):
        stem_x = round(x) + HEAD_WIDTH - 1
        draw.line((stem_x, top_y, stem_x, staff_y - offsets[0] * LINE_SPACING),
                  fill="black", width=1)

    for offset in offsets:
        draw_dots(draw, el, x + HEAD_WIDTH, staff_y - offset * LINE_SPACING)


def draw_rest(canvas, draw, el, x, staff_y):
    rest_type = get_duration_type(el)
    line3_y = staff_y - 2 * LINE_SPACING
    if rest_type == "whole":      # 第三线上方
        y = line3_y - LINE_SPACING
    elif rest_type == "half":     # 第三线下方
        y = line3_y + LINE_SPACING
    else:
        y = line3_y
    paste_glyph(canvas, REST_GLYPHS[rest_type], x, y, SYMBOL_FONT_SIZE)
    draw_dots(draw, el, x + HEAD_WIDTH, y)


def draw_dots(draw, el, x, y):
    for i in range(el.duration.dots):
        cx, cy = x + 5 + i * 5, y - LINE_SPACING / 2
        draw.ellipse((cx - 1.5, cy - 1.5, cx + 1.5, cy + 1.5), fill="black")


def draw_staff(canvas, draw, staff, system, staff_y, label_y):
    """
    绘制一行谱表。

    Args:
        staff_y: 第一线（最下线）的 Y 坐标
        label_y: 音名文字第一行的 Y 坐标
    """
    line_y = [staff_y - i * LINE_SPACING for i in range(LINE_COUNT)]
    right = system[-1].x + system[-1].width

    # 七条线和唱名
    for y, text in zip(line_y, SOLFEGE):
        draw.text((MARGIN_LEFT - 6, y), text, fill="black", font=smallFont, anchor="rm")
        draw.line((MARGIN_LEFT, y, right, y), fill="black", width=1)

    # 小节线
    for x in [m.x for m in system] + [right]:
        draw.line((x, line_y[-1], x, line_y[0]), fill="black", width=1)

    for measure in system:
        # 拍号：分子在第 4-7 线之间，分母在第 1-3 线之间
        ts = measure.time_signature
        if ts is not None:
            x = measure.x + MEASURE_PADDING + TIME_SIGNATURE_WIDTH / 2 - 4
            for number, y in (
                (ts.numerator, (line_y[3] + line_y[6]) / 2),
                (ts.denominator, (line_y[0] + line_y[2]) / 2),
            ):
                draw.text((x, y), str(number), fill="black", font=chineseFont, anchor="mm")

        for onset in measure.note_x:
            x = measure.x_of(onset)
            for el in staff.events.get(onset, []):
                if el.isRest:
                    draw_rest(canvas, draw, el, x, staff_y)
                else:
                    draw_note(canvas, draw, staff, el, x, staff_y)

            for offset, char, column in staff.accidentals_at(onset):
                paste_glyph(
                    canvas, char, x - (column + 1) * ACCIDENTAL_WIDTH,
                    staff_y - offset * LINE_SPACING, SYMBOL_FONT_SIZE,
                )

            for row, pitch in enumerate(staff.pitches_at(onset)):
                draw.text(
                    (x + HEAD_WIDTH / 2, label_y + row * NAME_LABEL_HEIGHT),
                    pitch.nameWithOctave.replace("-", "b"),
                    fill="black", font=smallFont, anchor="mt",
                )


def measure_staff_extent(staff, system):
    """返回该行谱表在第一线以上、以下各需要多少像素，以及音名文字的行数。"""
    highest, lowest, rows = LINE_COUNT - 1, 0, 0
    above = highest * LINE_SPACING
    for measure in system:
        for onset in measure.note_x:
            pitches = staff.pitches_at(onset)
            if pitches:
                highest = staff.line_offset(pitches[0])
                above = max(above, highest * LINE_SPACING + STEM_HEIGHT)
                lowest = min(lowest, staff.line_offset(pitches[-1]))
                rows = max(rows, len(pitches))
    return above + 8, -lowest * LINE_SPACING + 12, rows


# --------------------------------- 主入口 ---------------------------------

def get_key_timeline(score):
    """返回 [(时间, 文字)]，只保留真正发生变化的调号。"""
    timeline = {}
    for k in score.flatten().getElementsByClass(music21.key.KeySignature):
        # Key 已经带有调式；对它再调用 asKey() 会把小调变成大调
        kobj = k if isinstance(k, music21.key.Key) else k.asKey()
        name = kobj.tonic.name.replace("-", "b")
        timeline.setdefault(k.offset, name + ("m" if kobj.mode == "minor" else ""))
    timeline.setdefault(0.0, "C")

    changes = []
    for offset, name in sorted(timeline.items()):
        if not changes or changes[-1][1] != name:
            changes.append((offset, name))
    return changes


def draw_seven_staff(score: music21.stream.Score, output_path: str):
    parts = list(score.parts)[:2]
    staves = [Staff(config, part) for config, part in zip((TREBLE, BASS), parts)]

    time_signatures = sorted(
        {ts.offset: ts for ts in
         score.flatten().getElementsByClass(music21.meter.TimeSignature)}.items()
    )
    measures = build_measures(staves, parts, time_signatures)
    systems = break_into_systems(measures)
    key_timeline = get_key_timeline(score)

    # 先确定每行谱表的 Y 坐标（由该行实际的最高、最低音决定），再创建画布
    rows = []
    y = TITLE_HEIGHT
    for system in systems:
        key_y = y
        y += KEY_LABEL_HEIGHT
        placed = []
        for staff in staves:
            above, below, label_rows = measure_staff_extent(staff, system)
            staff_y = y + above
            label_y = staff_y + below
            placed.append((staff, staff_y, label_y))
            y = label_y + label_rows * NAME_LABEL_HEIGHT + STAFF_GAP
        rows.append((system, key_y, placed))
        y += SYSTEM_GAP

    # 单个小节比画布还宽时，加宽画布
    canvas_width = max(
        [CANVAS_WIDTH] + [int(s[-1].x + s[-1].width) + MARGIN_RIGHT for s in systems]
    )
    canvas = Image.new("RGB", (canvas_width, int(y)), "white")
    draw = ImageDraw.Draw(canvas)

    title = score.metadata.title or "Untitled"
    draw.text((canvas_width / 2, 10), title, font=chineseFont, fill="black", anchor="mt")

    for system, key_y, placed in rows:
        # 调号文字标在小节上方
        for measure in system:
            for offset, name in key_timeline:
                if measure.start <= offset < measure.end:
                    draw.text((measure.x, key_y), f"Key: {name}",
                              fill="darkblue", font=chineseFont)
        for staff, staff_y, label_y in placed:
            draw_staff(canvas, draw, staff, system, staff_y, label_y)

    canvas.save(output_path)
    canvas.show()
    print(f"✅ 七线谱已保存到: {output_path}")


# --------------------------------- 文件解析 ---------------------------------

def normalize_abc_voices(text):
    """
    music21 只会按数字编号（V:1、V:2）拆分声部，而且要求每个声部的内容连在一起；
    遇到 [V:RH] 这样的命名声部会把左右手首尾相接成一个声部。
    这里把同一声部的各行归到一起，并按出现顺序改成数字编号。
    """
    key_line = re.search(r"(?m)^K:.*$", text)
    if key_line is None:
        return text
    head, body = text[:key_line.end()], text[key_line.end():]

    voices = {}
    common = []        # 第一个声部标记之前的内容
    current = common
    for line in body.strip("\n").split("\n"):
        match = re.match(r"\[V:\s*([^\]\s]+)[^\]]*\]\s*(.*)|V:\s*(\S+)", line)
        if match:
            current = voices.setdefault(match.group(1) or match.group(3), [])
            line = match.group(2)
        if line:
            current.append(line)
    if not voices:
        return text

    head = re.sub(r"(?m)^V:.*\n", "", head)
    lines = [head] + common
    for number, content in enumerate(voices.values(), start=1):
        lines += [f"V:{number}"] + content
    return "\n".join(lines) + "\n"


def parse(filePath: str):
    if filePath.endswith(".abc"):
        with open(filePath, "rb") as f:
            data = f.read()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")  # 老的中文 abc 文件
        text = text.replace("\r\n", "\n")
        return music21.converter.parse(normalize_abc_voices(text), format="abc")
    elif filePath.endswith(".musicxml") or filePath.endswith(".mxl"):
        return music21.converter.parse(filePath)
    else:
        print("Invalid file type")
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    score = parse(args.input)
    if score is None:
        exit(1)

    print(f"标题: {score.metadata.title}")
    print(f"声部数量: {len(score.parts)}")
    if features.check("raqm"):
        print("✅ 系统支持 RAQM 布局引擎，将启用高级字体特性。")
    else:
        print("⚠️ 系统不支持 RAQM。将使用基础布局。")

    chineseFont = ImageFont.truetype("assets/puhuiti.otf", 16)
    smallFont = ImageFont.truetype("assets/puhuiti.otf", 10)

    draw_seven_staff(score, args.output)
