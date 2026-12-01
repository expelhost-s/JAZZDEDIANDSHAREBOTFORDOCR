"""Animated icon art for the bot: every icon is drawn here with Pillow (no emoji font, no image files) and turned into
a small transparent animated GIF that the bot uploads as an animated Discord emoji.
ICONS maps an emoji's first code point (hex) to its drawing function; gif(cp) returns the GIF bytes."""
VERSION = "jz2"          # bump this when the artwork changes: the bot then re-uploads the icons
import math
from PIL import Image, ImageChops, ImageDraw

LIME, TEAL, RED, AMBER = (198, 255, 59), (29, 224, 160), (255, 71, 87), (255, 184, 77)
BLUE, GRAY, WHITE, INK = (77, 166, 255), (140, 146, 158), (246, 248, 250), (14, 20, 10)
DARK, ORANGE, PURPLE, BROWN = (30, 40, 22), (255, 140, 60), (150, 120, 255), (150, 98, 58)


def sh(col, k):                                  # darker (<1) / lighter (>1) shade
    return tuple(max(0, min(255, int(v * k if k < 1 else v + (255 - v) * (k - 1)))) for v in col[:3])


def sine(t):
    return 0.5 - 0.5 * math.cos(2 * math.pi * t)


def clamp(x):
    return max(0.0, min(1.0, x))


class Cv:
    def __init__(self, size):
        self.k, self.size = size / 100.0, size
        self.im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.im)

    def P(self, l):
        return [(x * self.k, y * self.k) for x, y in l]

    def el(self, cx, cy, rx, ry=None, fill=None, out=None, w=0):
        ry = rx if ry is None else ry
        k = self.k
        self.d.ellipse([(cx - rx) * k, (cy - ry) * k, (cx + rx) * k, (cy + ry) * k], fill=fill, outline=out, width=max(1, int(w * k)) if out else 0)

    def rr(self, x0, y0, x1, y1, r, fill=None, out=None, w=0):
        k = self.k
        self.d.rounded_rectangle([x0 * k, y0 * k, x1 * k, y1 * k], radius=r * k, fill=fill, outline=out, width=max(1, int(w * k)) if out else 0)

    def poly(self, l, fill):
        self.d.polygon(self.P(l), fill=fill)

    def line(self, l, col, w):
        k = self.k
        self.d.line(self.P(l), fill=col, width=int(w * k), joint="curve")
        for x, y in (l[0], l[-1]):
            self.el(x, y, w / 2, fill=col)

    def arc(self, cx, cy, r, a0, a1, col, w):
        k = self.k
        self.d.arc([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k], a0, a1, fill=col, width=int(w * k))
        for a in (a0, a1):
            self.el(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)), w / 2, fill=col)

    def ring(self, cx, cy, r, col, w, alpha):    # translucent ring (alpha-composited)
        if alpha <= 0:
            return
        lay = Image.new("RGBA", self.im.size, (0, 0, 0, 0))
        k = self.k
        ImageDraw.Draw(lay).ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k], outline=tuple(col[:3]) + (int(255 * alpha),), width=max(1, int(w * k)))
        self.im.alpha_composite(lay)

    def spin(self, deg):
        self.im = self.im.rotate(deg, resample=Image.Resampling.BICUBIC)
        self.d = ImageDraw.Draw(self.im)


# every icon: f(c, t) draws on canvas c; may return (scale, rotation_deg, dx, dy) applied to the finished picture
def dot(col):
    def f(c, t):
        c.ring(50, 50, 28 + 16 * t, col, 3.2, 1 - t)
        r = 26 + 2 * sine(t)
        c.el(50, 50, r, fill=sh(col, .62))
        c.el(50, 50, r - 3.6, fill=col)
        c.el(41, 40, 8, 5.5, fill=(255, 255, 255, 140))
    return f


def check(c, t):
    c.el(50, 50, 38, fill=DARK, out=LIME, w=5)
    pts = [(30, 52), (44, 66), (71, 36)]
    p = clamp((t - .04) / .42) * 2
    for i in (0, 1):
        q = clamp(p - i)
        if q > 0:
            (x0, y0), (x1, y1) = pts[i], pts[i + 1]
            c.line([pts[i], (x0 + (x1 - x0) * q, y0 + (y1 - y0) * q)], LIME, 9)
    u = clamp((t - .5) / .5)
    if t > .5:
        c.ring(50, 50, 40 + 8 * u, LIME, 2.5, .8 * (1 - u))


def cross(c, t):
    c.el(50, 50, 38, fill=RED)
    c.line([(35, 35), (65, 65)], WHITE, 9)
    c.line([(65, 35), (35, 65)], WHITE, 9)
    return (1, 10 * math.sin(4 * math.pi * t) * (t < .6), 0, 0)


def warn(c, t):
    c.poly([(50, 10), (94, 86), (6, 86)], sh(AMBER, .75))
    c.poly([(50, 18), (86, 81), (14, 81)], AMBER)
    c.line([(50, 38), (50, 60)], INK, 8)
    c.el(50, 72, 4.6, fill=INK)
    return (1, 9 * math.sin(4 * math.pi * t) * (t < .6), 0, 0)


def play(c, t):
    c.el(50, 50, 38, fill=sh(TEAL, .6))
    c.el(50, 50, 34, fill=TEAL)
    c.poly([(42, 33), (42, 67), (70, 50)], INK)
    return (0.94 + 0.08 * sine(t), 0, 0, 0)


def stop(c, t):
    c.el(50, 50, 38, fill=sh(RED, .6))
    c.el(50, 50, 34, fill=RED)
    c.rr(36, 36, 64, 64, 4, fill=WHITE)
    return (0.94 + 0.08 * sine(t), 0, 0, 0)


def arrowhead(c, x, y, ang, col, s=10):
    a = math.radians(ang)
    c.poly([(x + s * math.cos(a), y + s * math.sin(a)),
            (x + s * math.cos(a + 2.4), y + s * math.sin(a + 2.4)),
            (x + s * math.cos(a - 2.4), y + s * math.sin(a - 2.4))], col)


def refresh(c, t):
    col = TEAL
    c.arc(50, 50, 30, 20, 290, col, 10)
    arrowhead(c, 50 + 30 * math.cos(math.radians(290)) + 3, 50 + 30 * math.sin(math.radians(290)) + 2, 20, col, 15)
    c.spin(-360 * t)


def restart(c, t):
    c.arc(50, 50, 28, 200, 340, LIME, 10)
    c.arc(50, 50, 28, 20, 160, LIME, 10)
    for a in (340, 160):
        x, y = 50 + 28 * math.cos(math.radians(a)), 50 + 28 * math.sin(math.radians(a))
        arrowhead(c, x - 4 * math.cos(math.radians(a + 90)), y - 4 * math.sin(math.radians(a + 90)), a + 90, LIME, 15)
    c.spin(-360 * t)


def hourglass(c, t):
    f = clamp((t - .0) / .8)
    c.rr(22, 10, 78, 18, 4, fill=LIME)
    c.rr(22, 82, 78, 90, 4, fill=LIME)
    c.poly([(28, 18), (72, 18), (54, 50), (72, 82), (28, 82), (46, 50)], (200, 235, 240, 70))
    top = 22 * (1 - f)
    if top > 0.5:
        c.poly([(34, 24 + (22 - top)), (66, 24 + (22 - top)), (52, 47), (48, 47)], AMBER)
    c.line([(50, 46), (50, 82 - 14 * f)], AMBER, 2.4) if f < 1 else None
    c.poly([(30 + 8 * (1 - f), 80), (70 - 8 * (1 - f), 80), (50, 80 - 30 * f)], AMBER)
    return (1, 180 * clamp((t - .85) / .15), 0, 0)


def stopwatch(c, t):
    c.rr(42, 6, 58, 14, 3, fill=LIME)
    c.el(50, 55, 34, fill=DARK, out=LIME, w=5)
    for i in range(12):
        a = math.radians(i * 30)
        c.line([(50 + 27 * math.sin(a), 55 - 27 * math.cos(a)), (50 + 24 * math.sin(a), 55 - 24 * math.cos(a))], sh(LIME, .8), 2.4)
    a = 2 * math.pi * t
    c.line([(50, 55), (50 + 22 * math.sin(a), 55 - 22 * math.cos(a))], AMBER, 5)
    c.el(50, 55, 4.5, fill=LIME)


def gear(c, t):
    pts = []
    for i in range(16):
        a = math.pi * 2 * i / 16
        r = 40 if i % 2 == 0 else 31
        pts += [(50 + r * math.cos(a - .12), 50 + r * math.sin(a - .12)), (50 + r * math.cos(a + .12), 50 + r * math.sin(a + .12))]
    c.poly(pts, LIME)
    c.el(50, 50, 28, fill=LIME)
    c.el(50, 50, 13, fill=INK)
    c.el(50, 50, 7, fill=sh(LIME, .6))
    c.spin(-360 * t * 0.5 if False else -360 * t)


def monitor(c, t):
    c.rr(8, 14, 92, 70, 8, fill=sh(TEAL, .5))
    c.rr(13, 19, 87, 65, 4, fill=INK)
    c.line([(24, 32), (34, 41), (24, 50)], LIME, 5)
    if t < .55:
        c.rr(42, 47, 58, 53, 2, fill=LIME)
    c.rr(44, 70, 56, 82, 1, fill=sh(TEAL, .5))
    c.rr(30, 82, 70, 90, 4, fill=sh(TEAL, .5))


def rack(c, t):
    for row in range(2):
        y = 12 + row * 40
        c.rr(10, y, 90, y + 34, 8, fill=DARK, out=LIME, w=4)
        for n in range(3):
            lit = (int(t * 6) + row + n) % 3 == 0
            c.el(26 + n * 12, y + 17, 4.4, fill=LIME if lit else sh(LIME, .35))
        c.line([(62, y + 17), (80, y + 17)], sh(LIME, .6), 4)


def sshx(c, t):
    """The SSHX logo: purple gradient rounded square, white inner frame and a bold white X (+ a shine sweep)."""
    k, W = c.k, c.size
    grad = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for y in range(W):                                         # lighter top-left -> deeper bottom-right
        f = y / W
        gd.line([(0, y), (W, y)], fill=(int(138 - 62 * f), int(96 - 52 * f), int(236 - 62 * f), 255))
    mask = Image.new("L", (W, W), 0)
    ImageDraw.Draw(mask).rounded_rectangle([5 * k, 5 * k, 95 * k, 95 * k], radius=24 * k, fill=255)
    c.im.paste(grad, (0, 0), mask)
    c.rr(17, 17, 83, 83, 13, out=WHITE, w=5.2)
    for (x0, y0), (x1, y1) in (((33, 33), (67, 67)), ((67, 33), (33, 67))):     # flat-ended bold X
        dx, dy = x1 - x0, y1 - y0
        n = math.hypot(dx, dy)
        ox, oy = -dy / n * 6.2, dx / n * 6.2
        c.poly([(x0 + ox, y0 + oy), (x1 + ox, y1 + oy), (x1 - ox, y1 - oy), (x0 - ox, y0 - oy)], WHITE)
    x = -40 + 190 * clamp(t / .7)                              # shine sweep, clipped to the logo shape
    if t < .7:
        sh_ = Image.new("RGBA", (W, W), (0, 0, 0, 0))
        ImageDraw.Draw(sh_).polygon([((x) * k, 0), ((x + 14) * k, 0), ((x - 26) * k, W), ((x - 40) * k, W)], fill=(255, 255, 255, 95))
        sh_.putalpha(ImageChops.multiply(sh_.getchannel("A"), mask))
        c.im.alpha_composite(sh_)
    return (1 + 0.05 * sine(t), 0, 0, 0)


def disc(c, t):
    c.el(50, 50, 40, fill=(210, 220, 235))
    c.el(50, 50, 40, out=(120, 135, 160), w=3, fill=None)
    for i in range(3):
        a = 2 * math.pi * t * -1 + i * 2.09
        c.poly([(50, 50), (50 + 38 * math.cos(a), 50 + 38 * math.sin(a)), (50 + 38 * math.cos(a + .6), 50 + 38 * math.sin(a + .6))], (160, 200, 255))
    c.el(50, 50, 13, fill=INK)
    c.el(50, 50, 6, fill=(210, 220, 235))
    c.el(50, 50, 40, out=(120, 135, 160), w=3)


def trash(c, t):
    lift = 9 * sine(t * 2 % 1) if t < .5 else 0
    c.poly([(24, 34), (76, 34), (70, 90), (30, 90)], sh(GRAY, .8))
    for x in (40, 50, 60):
        c.line([(x, 44), (x - (x - 50) * 0.1, 80)], INK, 3.4)
    c.rr(18 - 0, 22 - lift, 82, 32 - lift, 3, fill=GRAY)
    c.rr(40, 14 - lift, 60, 23 - lift, 3, fill=GRAY)


def calendar(c, t):
    c.rr(10, 16, 90, 90, 9, fill=WHITE)
    c.rr(10, 16, 90, 38, 9, fill=RED)
    c.rr(10, 30, 90, 38, 0, fill=RED)
    for x in (30, 70):
        c.rr(x - 3, 8, x + 3, 24, 3, fill=INK)
    n = int(t * 8)
    for i in range(6):
        x, y = 24 + (i % 3) * 21, 52 + (i // 3) * 20
        c.rr(x - 6, y - 6, x + 6, y + 6, 3, fill=LIME if i == n % 6 else (205, 210, 218))


def user(c, t):
    c.ring(50, 50, 34 + 8 * t, LIME, 3, 1 - t)
    c.el(50, 36, 15, fill=TEAL)
    c.poly([(20, 88), (22, 66), (36, 56), (64, 56), (78, 66), (80, 88)], TEAL)
    c.el(50, 36, 15, fill=LIME)
    c.poly([(22, 86), (24, 68), (36, 58), (64, 58), (76, 68), (78, 86)], LIME)


def users(c, t):
    c.el(34, 34, 13, fill=sh(TEAL, .8))
    c.poly([(8, 82), (10, 62), (22, 52), (46, 52), (58, 62), (60, 82)], sh(TEAL, .8))
    c.el(64, 38, 15, fill=LIME)
    c.poly([(36, 90), (38, 68), (50, 58), (78, 58), (90, 68), (92, 90)], LIME)
    return (1, 0, 0, -2 * sine(t))


def penguin(c, t):
    c.el(50, 56, 32, 38, fill=(36, 42, 56))
    c.el(50, 62, 20, 29, fill=WHITE)
    c.el(50, 28, 20, 19, fill=(36, 42, 56))
    c.el(42, 26, 5.5, 6.5, fill=WHITE); c.el(58, 26, 5.5, 6.5, fill=WHITE)
    c.el(43, 27, 2.4, fill=INK); c.el(57, 27, 2.4, fill=INK)
    c.poly([(42, 34), (58, 34), (50, 43)], ORANGE)
    c.el(36, 92, 11, 5, fill=ORANGE); c.el(64, 92, 11, 5, fill=ORANGE)
    return (1, 7 * math.sin(2 * math.pi * t), 0, 0)


def chip(c, t):
    for i in range(4):
        v = 24 + i * 17
        lit = int(t * 8) % 4 == i
        for (x0, y0, x1, y1) in ((v - 3, 6, v + 3, 22), (v - 3, 78, v + 3, 94), (6, v - 3, 22, v + 3), (78, v - 3, 94, v + 3)):
            c.rr(x0, y0, x1, y1, 2, fill=LIME if lit else sh(LIME, .5))
    c.rr(18, 18, 82, 82, 9, fill=DARK, out=LIME, w=5)
    p = sine(t)
    c.rr(36 - 2 * p, 36 - 2 * p, 64 + 2 * p, 64 + 2 * p, 5, fill=LIME)


def tag(c, t):
    c.poly([(10, 50), (40, 14), (88, 14), (88, 62), (52, 90)], AMBER)
    c.poly([(16, 50), (42, 20), (82, 20), (82, 58), (52, 84)], sh(AMBER, 1.25))
    c.el(66, 36, 7, fill=INK)
    return (1, 10 * math.sin(2 * math.pi * t), 0, 0)


def antenna(c, t):
    c.el(50, 78, 7, fill=LIME)
    c.line([(50, 78), (50, 56)], LIME, 5)
    for i in range(3):
        tt = (t + i / 3) % 1
        r = 14 + 30 * tt
        a = int(255 * (1 - tt) ** 1.2)
        lay = Image.new("RGBA", c.im.size, (0, 0, 0, 0))
        k = c.k
        ImageDraw.Draw(lay).arc([(50 - r) * k, (56 - r) * k, (50 + r) * k, (56 + r) * k], 225, 315, fill=LIME + (a,), width=int(5 * k))
        c.im.alpha_composite(lay)


def box(c, t):
    b = 5 * abs(math.sin(math.pi * t))
    c.poly([(50, 14 - b), (90, 32 - b), (50, 50 - b), (10, 32 - b)], sh(BROWN, 1.5))
    c.poly([(10, 32 - b), (50, 50 - b), (50, 90 - b), (10, 70 - b)], BROWN)
    c.poly([(90, 32 - b), (50, 50 - b), (50, 90 - b), (90, 70 - b)], sh(BROWN, .78))
    c.poly([(44, 47 - b), (56, 53 - b), (56, 66 - b), (44, 60 - b)], sh(AMBER, .9))


def chart(c, t):
    c.line([(14, 12), (14, 86), (90, 86)], sh(LIME, .6), 5)
    pts = [(22, 70), (40, 52), (54, 62), (82, 24)]
    p = clamp(t / .7) * 3
    seg = []
    for i in range(3):
        if p >= i:
            q = min(1, p - i)
            a, b = pts[i], pts[i + 1]
            if i == 0:
                seg.append(a)
            seg.append((a[0] + (b[0] - a[0]) * q, a[1] + (b[1] - a[1]) * q))
    if len(seg) > 1:
        c.line(seg, LIME, 7)
        arrowhead(c, seg[-1][0], seg[-1][1], -40, LIME, 11) if p >= 3 else None
    c.el(*seg[-1], 5, fill=WHITE) if seg else None


def download(c, t):
    d = 8 * sine(t)
    c.poly([(14, 62), (30, 62), (30, 78), (70, 78), (70, 62), (86, 62), (86, 90), (14, 90)], TEAL)
    c.line([(50, 8 + d), (50, 50 + d)], LIME, 11)
    arrowhead(c, 50, 62 + d, 90, LIME, 22)


def mail(c, t):
    d = 6 * sine(t)
    c.rr(10, 36, 90, 90, 8, fill=WHITE)
    c.line([(14, 42), (50, 68), (86, 42)], (150, 160, 175), 5)
    c.line([(50, 4 + d), (50, 28 + d)], LIME, 8)
    arrowhead(c, 50, 36 + d, 90, LIME, 14)


def point_down(c, t):
    for i in range(2):
        y = 20 + i * 26 + 10 * sine(t) * (1 if i else .6)
        c.line([(24, y), (50, y + 22), (76, y)], LIME if i == 0 else TEAL, 11)


def wrench(c, t):
    c.line([(30, 70), (66, 34)], sh(GRAY, 1.1), 14)
    c.el(70, 30, 20, fill=sh(GRAY, 1.1))
    c.poly([(70, 30), (88, 12), (96, 28)], (0, 0, 0, 0))
    c.d.polygon(c.P([(70, 30), (92, 6), (100, 34)]), fill=(0, 0, 0, 0))
    c.el(26, 74, 9, fill=sh(GRAY, .8))
    return (1, 14 * math.sin(2 * math.pi * t), 0, 0)


def broom(c, t):
    c.line([(80, 12), (46, 52)], BROWN, 8)
    c.poly([(30, 44), (60, 56), (42, 92), (10, 80)], AMBER)
    for i in range(4):
        c.line([(22 + i * 9, 62 + i * 3), (16 + i * 9, 84 + i * 2)], sh(AMBER, .7), 2.5)
    s = sine(t)
    c.line([(82, 70), (82, 82)], LIME, 3 + 2 * s); c.line([(76, 76), (88, 76)], LIME, 3 + 2 * s)
    return (1, 12 * math.sin(2 * math.pi * t), 0, 0)


def sliders(c, t):
    for i in range(3):
        x = 22 + i * 28
        c.rr(x - 3, 10, x + 3, 90, 3, fill=sh(TEAL, .55))
        y = 50 + 28 * math.sin(2 * math.pi * (t + i / 3))
        c.rr(x - 3, y, x + 3, 90, 3, fill=TEAL)
        c.el(x, y, 9, fill=LIME)


def house(c, t):
    c.rr(20, 44, 80, 90, 4, fill=sh(AMBER, .9))
    c.poly([(6, 48), (50, 8), (94, 48)], RED)
    c.rr(42, 62, 58, 90, 3, fill=BROWN)
    c.rr(28, 54, 40, 66, 2, fill=(200, 235, 255))
    c.rr(60, 54, 72, 66, 2, fill=(255, 235, 150) if t < .5 else (200, 235, 255))
    return (1, 0, 0, -3 * sine(t))


def robot(c, t):
    c.line([(50, 8), (50, 22)], LIME, 4)
    c.el(50, 8, 5 + 1.5 * sine(t), fill=RED if t < .5 else sh(RED, .55))
    c.rr(14, 22, 86, 82, 14, fill=GRAY)
    c.rr(20, 30, 80, 72, 10, fill=INK)
    blink = .45 < t < .55
    for x in (37, 63):
        c.el(x, 50, 8, 1.6 if blink else 8, fill=LIME)
    c.rr(4, 42, 12, 62, 3, fill=sh(GRAY, .8)); c.rr(88, 42, 96, 62, 3, fill=sh(GRAY, .8))


def puzzle(c, t):
    c.rr(16, 28, 76, 88, 6, fill=TEAL)
    c.el(46, 28, 11, fill=TEAL); c.el(76, 58, 11, fill=TEAL)
    c.el(16, 58, 10, fill=(0, 0, 0, 0)); c.d.ellipse([6 * c.k, 48 * c.k, 26 * c.k, 68 * c.k], fill=(0, 0, 0, 0))
    c.el(46, 28, 7, fill=sh(TEAL, 1.3))
    return (1, 8 * math.sin(2 * math.pi * t), 0, 0)


def crown(c, t):
    c.poly([(10, 78), (6, 30), (30, 52), (50, 18), (70, 52), (94, 30), (90, 78)], AMBER)
    c.rr(10, 74, 90, 88, 4, fill=sh(AMBER, .8))
    for x, col in ((28, RED), (50, BLUE), (72, RED)):
        c.el(x, 66, 5, fill=col)
    x = -20 + 140 * t
    c.poly([(x, 20), (x + 8, 20), (x - 10, 80), (x - 18, 80)], (255, 255, 255, 110))


def shield(c, t):
    c.poly([(50, 6), (88, 20), (84, 58), (50, 94), (16, 58), (12, 20)], sh(TEAL, .65))
    c.poly([(50, 14), (80, 26), (77, 56), (50, 84), (23, 56), (20, 26)], TEAL)
    c.line([(36, 50), (47, 62), (66, 38)], INK, 7)
    return (0.94 + 0.08 * sine(t), 0, 0, 0)


def lock(kind):
    def f(c, t):
        up = {"closed": 0, "open": 14 * sine(t), "key": 0}[kind]
        c.arc(50, 38 - up, 20, 180, 360, LIME if kind != "open" else TEAL, 9)
        c.line([(30, 38 - up), (30, 46)], LIME if kind != "open" else TEAL, 9)
        if kind != "open":
            c.line([(70, 38), (70, 46)], LIME, 9)
        c.rr(18, 46, 82, 90, 9, fill=AMBER)
        c.el(50, 64, 6, fill=INK); c.rr(47, 66, 53, 78, 2, fill=INK)
        if kind == "key":
            x = 10 + 8 * sine(t)
            c.el(78, 84, 11, fill=(255, 235, 150)); c.el(78, 84, 4, fill=INK)
            c.rr(60, 82, 78, 86, 2, fill=(255, 235, 150))
            return (1, 10 * math.sin(2 * math.pi * t), 0, 0)
        if kind == "closed":
            return (0.94 + 0.07 * sine(t), 0, 0, 0)
        return (1, 0, 0, 0)
    return f


def star(c, t):
    pts = []
    for i in range(10):
        a = -math.pi / 2 + i * math.pi / 5
        r = 42 if i % 2 == 0 else 19
        pts.append((50 + r * math.cos(a), 52 + r * math.sin(a)))
    c.poly(pts, AMBER)
    c.poly([(50 + (x - 50) * .62, 52 + (y - 52) * .62) for x, y in pts], (255, 235, 150))
    return (0.82 + 0.2 * sine(t), 25 * math.sin(2 * math.pi * t), 0, 0)


def idcard(c, t):
    c.rr(8, 20, 92, 82, 9, fill=sh(PURPLE, .75))
    c.rr(12, 24, 88, 78, 6, fill=PURPLE)
    c.el(32, 44, 9, fill=WHITE)
    c.poly([(18, 70), (22, 56), (42, 56), (46, 70)], WHITE)
    c.line([(56, 42), (80, 42)], WHITE, 5); c.line([(56, 58), (74, 58)], sh(WHITE, .8), 5)
    x = -30 + 160 * t
    c.poly([(x, 24), (x + 10, 24), (x - 8, 78), (x - 18, 78)], (255, 255, 255, 90))


def pencil(c, t):
    c.poly([(70, 8), (92, 30), (38, 84), (12, 90), (16, 62)], AMBER)
    c.poly([(70, 8), (92, 30), (82, 40), (60, 18)], RED)
    c.poly([(16, 62), (38, 84), (12, 90)], (255, 225, 190))
    c.poly([(11, 79), (22, 90), (12, 90)], INK)
    return (1, 8 * math.sin(2 * math.pi * t), 0, 0)


ICONS = {}
for cps, fn in (("1f7e2", dot(TEAL)), ("1f534", dot(RED)), ("1f535", dot(BLUE)), ("1f7e0", dot(ORANGE)), ("1f7e1", dot(AMBER)),
                ("26aa", dot((235, 238, 245))), ("26ab", dot((70, 74, 84))), ("2705", check), ("274c", cross), ("26a0", warn),
                ("25b6", play), ("23f9", stop), ("1f504", refresh), ("1f501", restart), ("23f3 231b", hourglass), ("23f1", stopwatch),
                ("2699", gear), ("1f5a5", monitor), ("1f5a7", rack), ("1f517", sshx), ("1f4bf 1f4bd", disc), ("1f5d1", trash),
                ("1f4c5", calendar), ("1f464", user), ("1f465", users), ("1f427", penguin), ("1f9e0", chip), ("1f3f7", tag),
                ("1f4e1", antenna), ("1f4e6", box), ("1f4c8", chart), ("1f4e5", download), ("1f4e9", mail), ("1f447", point_down),
                ("1f6e0", wrench), ("1f9f9", broom), ("1f39b", sliders), ("1f3e0", house), ("1f916", robot), ("1f9e9", puzzle),
                ("1f451", crown), ("1f6e1", shield), ("1f512", lock("closed")), ("1f513", lock("open")), ("1f510", lock("key")),
                ("1f31f", star), ("1f194", idcard), ("270f", pencil)):
    for cp in cps.split():
        ICONS[cp] = fn

SIZE, FRAMES, MS, SS = 96, 20, 50, 4


def frames(cp):
    import io
    fn, out = ICONS[cp], []
    for k in range(FRAMES):
        c = Cv(SIZE * SS)
        r = fn(c, k / FRAMES)
        im = c.im
        if r:
            s, rot, dx, dy = r
            if abs(s - 1) > 1e-3:
                n = int(im.width * s)
                im = im.resize((n, n), Image.Resampling.LANCZOS)
                cv = Image.new("RGBA", c.im.size, (0, 0, 0, 0)); cv.alpha_composite(im, ((cv.width - n) // 2, (cv.height - n) // 2)); im = cv
            if rot:
                im = im.rotate(rot, resample=Image.Resampling.BICUBIC)
            if dx or dy:
                cv = Image.new("RGBA", im.size, (0, 0, 0, 0)); cv.alpha_composite(im, (int(dx * c.k), int(dy * c.k))) if dy >= 0 and dx >= 0 else cv.paste(im, (int(dx * c.k), int(dy * c.k))); im = cv
        out.append(im.resize((SIZE, SIZE), Image.Resampling.LANCZOS))
    return out


def gif(cp):
    import io
    pal = []
    for fr in frames(cp):
        p = fr.convert("RGB").quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        p.paste(255, mask=fr.getchannel("A").point(lambda v: 255 if v < 110 else 0))
        p.info["transparency"] = 255
        pal.append(p)
    b = io.BytesIO()
    pal[0].save(b, "GIF", save_all=True, append_images=pal[1:], duration=MS, loop=0, disposal=2, transparency=255)
    return b.getvalue()


