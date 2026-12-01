#!/usr/bin/env python3
"""
Shared VPS Bot
PROOT edition: runs INSIDE a Docker-container VPS (no docker / LXC / root-on-host needed)
-------------------------------------
* Every VPS is an Ubuntu 22.04 / 24.04 rootfs run with proot (fake root, no privileges needed).
* RAM + CPU are shared with the host. Disk is a SOFT quota (shown on the panel, not hard-enforced).
* Needs: python3, proot (apt install proot), curl/tar. Token from .env -> DISCORD_TOKEN=...
* VPS processes survive bot restarts; the bot auto-starts VPS after the host/container restarts.
"""
import asyncio, hashlib, os, platform, re, secrets, shutil, signal, socket, sqlite3, subprocess, tarfile, time, urllib.request, uuid, logging
from collections import deque
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
PREFIX = os.getenv("PREFIX", "2")
# SERVER_NAME = your hosting brand: shown on every card, in the help menu and as the hostname prefix of every VPS.
# HOST_NAME   = the "Host:" line neofetch shows inside every VPS (kept separate from the server name).
BRAND = (os.getenv("SERVER_NAME") or os.getenv("BRAND") or "KlyroCloud").strip()
HOST_NAME = (os.getenv("HOST_NAME") or "KlyroCloud").strip()
HOST_SLUG = re.sub(r"[^a-z0-9]", "", BRAND.lower()) or "vps"      # hostname prefix: klyrocloud-<user>-<id>
LOGO = os.getenv("BRAND_LOGO_URL", "")
BANNER = os.getenv("BRAND_BANNER_URL", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
EXPIRY_DAYS = int(os.getenv("EXPIRY_DAYS", "30"))          # 0 = never expires
PROOT = os.getenv("PROOT_BIN", "proot")
LIVE_INTERVAL = max(1, int(os.getenv("LIVE_INTERVAL", "1")))   # seconds between live panel refreshes
DEFAULT_LIMIT = int(os.getenv("DEFAULT_VPS_LIMIT", "3"))       # default max VPS per user (admins exempt)
DISK_DIR = os.getenv("DISK_DIR", "/var/lib/vpsbot")
DB_PATH = os.getenv("DB_PATH", "vpsbot.db")
def _hardlinks_native():
    """proot's --link2symlink can corrupt dpkg (status file vanishes). Only use it when the disk really can't hard-link.
    Override with PROOT_L2S=1 (force on) or PROOT_L2S=0 (force off)."""
    mode = os.getenv("PROOT_L2S", "auto").strip().lower()
    if mode in ("1", "on", "yes", "true"):
        return False
    if mode in ("0", "off", "no", "false"):
        return True
    a = f"{DISK_DIR}/.hl_probe_{os.getpid()}"
    b = a + "_b"
    try:
        os.makedirs(DISK_DIR, exist_ok=True)
        open(a, "w").close()
        os.link(a, b)
        return True
    except OSError:
        return False
    finally:
        for f in (a, b):
            try:
                os.remove(f)
            except OSError:
                pass


NATIVE_HL = _hardlinks_native()

OS_OPTIONS = [("Ubuntu 22.04", "ubuntu:22.04"), ("Ubuntu 24.04", "ubuntu:24.04")]
START_TIME = time.time()
log = logging.getLogger("vpsbot")
logging.basicConfig(level=logging.INFO)
log.info("native hard links on %s: %s (proot --link2symlink %s)", DISK_DIR, NATIVE_HL, "OFF" if NATIVE_HL else "ON")

# ───────────────────────────── database ─────────────────────────────
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS user_limits(user_id INTEGER PRIMARY KEY, max_vps INTEGER);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY, added_by INTEGER, added_at TEXT);
CREATE TABLE IF NOT EXISTS nodes(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, host TEXT DEFAULT '', max_vps INTEGER DEFAULT 50);
CREATE TABLE IF NOT EXISTS vps(id TEXT PRIMARY KEY, owner INTEGER, node_id INTEGER, image TEXT,
  ram INTEGER, cpu INTEGER, disk INTEGER, mode TEXT DEFAULT 'opt', created TEXT, expires TEXT,
  purge INTEGER DEFAULT 0, free INTEGER DEFAULT 0);
""")
try:  # should this VPS be running? (used to auto-start after a restart)
    db.execute("ALTER TABLE vps ADD COLUMN up INTEGER DEFAULT 1")
except sqlite3.OperationalError:
    pass
try:  # remembers the DM control-panel message so its buttons keep working after a restart
    db.execute("ALTER TABLE vps ADD COLUMN dm_msg INTEGER")
except sqlite3.OperationalError:
    pass
try:  # container hostname: <servername>-<username>-<id>
    db.execute("ALTER TABLE vps ADD COLUMN hostname TEXT")
except sqlite3.OperationalError:
    pass
try:  # 1 = created with create-dedi: the VPS sees only its own plan and usage
    db.execute("ALTER TABLE vps ADD COLUMN dedi INTEGER DEFAULT 0")
except sqlite3.OperationalError:
    pass
if not db.execute("SELECT 1 FROM nodes").fetchone():
    db.execute("INSERT INTO nodes(name, host) VALUES('Local', '')")
db.commit()


def q(sql, *a):
    return db.execute(sql, a).fetchall()


def ex(sql, *a):
    db.execute(sql, a)
    db.commit()


def get_set(k, d=""):
    r = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else d


def put_set(k, v):
    ex("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, str(v))


def get_node(nid):
    r = q("SELECT * FROM nodes WHERE id=?", nid)
    return r[0] if r else None


def get_vps(vid):
    r = q("SELECT * FROM vps WHERE id=?", vid)
    return r[0] if r else None


def find_vps(owner, ref):
    """ref = 8-char VPS ID or the user's VPS number (1,2,3...)"""
    rows = q("SELECT * FROM vps WHERE owner=? ORDER BY rowid", owner)
    for i, v in enumerate(rows, 1):
        if v["id"] == ref or str(i) == ref:
            return v
    return None


def vps_number(v):
    ids = [r["id"] for r in q("SELECT id FROM vps WHERE owner=? ORDER BY rowid", v["owner"])]
    return ids.index(v["id"]) + 1 if v["id"] in ids else 0


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def cname(v):
    return f"vps-{v['id']}"


def is_admin_id(uid):
    """Owner admins (ADMIN_IDS in .env) + admins added in chat with admin-add."""
    return uid in ADMIN_IDS or bool(q("SELECT 1 FROM admins WHERE user_id=?", uid))


def is_admin(user):
    return is_admin_id(user.id)


admin_only = commands.check(lambda ctx: is_admin(ctx.author))

# ───────────────────────────── proot helpers ─────────────────────────────
async def run(*args, timeout=120, env=None):
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "", "timed out"
    return p.returncode, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()


CLK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower(), "amd64")
KEEP = {}                      # keeps asyncio Process objects alive so they get reaped
CPU_PREV = {}


def vdir(v):
    return f"{DISK_DIR}/{cname(v)}"


def rootfs(v):
    return f"{vdir(v)}/rootfs"


def _proot_supports(flag):
    """Old proot builds (e.g. apt's 5.1.0) reject --kill-on-exit, so probe --help once."""
    try:
        r = subprocess.run([PROOT, "--help"], capture_output=True, text=True, timeout=15)
        return flag in (r.stdout + r.stderr)
    except Exception:
        return False


KILL_ON_EXIT_OK = _proot_supports("--kill-on-exit")
log.info("proot --kill-on-exit supported: %s", KILL_ON_EXIT_OK)


# ── create-dedi: LXC-like resource view without LXD ──────────────────────────
DEDI_STATE = {}      # vps id -> [time, ticks, busy_jiffies, idle_jiffies, load]
DEDI_FILES = {"meminfo": "/proc/meminfo", "cpuinfo": "/proc/cpuinfo", "stat": "/proc/stat", "loadavg": "/proc/loadavg",
              "online": "/sys/devices/system/cpu/online", "present": "/sys/devices/system/cpu/present",
              "possible": "/sys/devices/system/cpu/possible"}


def is_dedi(v):
    return "dedi" in v.keys() and bool(v["dedi"])


def dedi_cores(v):
    """The host cores this VPS is pinned to (never more than the host has)."""
    host = sorted(os.sched_getaffinity(0))
    n = max(1, min(int(v["cpu"]), len(host)))
    start = int(hashlib.sha256(v["id"].encode()).hexdigest(), 16) % len(host)
    return [host[(start + i) % len(host)] for i in range(n)]


def _put(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _dedi_write_sync(v, pids=()):
    """Write this VPS's private /proc files from its plan and its OWN processes only."""
    d = f"{vdir(v)}/dedi"
    os.makedirs(d, exist_ok=True)
    n = len(dedi_cores(v))
    ticks, rss = _stats_sync(pids)
    total = int(v["ram"]) * 1048576                                    # kB
    used = min(total, rss // 1024)
    free = total - used
    _put(f"{d}/meminfo", "".join(f"{k + ':':<16}{x:>10} kB\n" for k, x in (
        ("MemTotal", total), ("MemFree", free), ("MemAvailable", free), ("Buffers", 0), ("Cached", 0),
        ("SwapCached", 0), ("Shmem", 0), ("SReclaimable", 0), ("SwapTotal", 0), ("SwapFree", 0))))

    t, jps = time.time(), os.sysconf("SC_CLK_TCK")
    st = DEDI_STATE.get(v["id"])
    if not st:
        st = DEDI_STATE[v["id"]] = [t, ticks, 0, int(uptime_secs(v) * jps), 0.0]
    elif t - st[0] >= 0.5:
        cap = (t - st[0]) * jps * n
        busy = min(cap, max(0, ticks - st[1]))
        st[:] = [t, ticks, st[2] + busy / n, st[3] + (cap - busy) / n, busy / (cap / n)]
    busy_j, idle_j = int(st[2]), int(st[3])
    row = f"{busy_j} 0 0 {idle_j} 0 0 0 0 0 0"
    _put(f"{d}/stat", f"cpu  {busy_j * n} 0 0 {idle_j * n} 0 0 0 0 0 0\n" + "".join(f"cpu{i} {row}\n" for i in range(n))
         + f"intr 0\nctxt 0\nbtime {int(t - uptime_secs(v))}\nprocesses {len(pids)}\nprocs_running 1\nprocs_blocked 0\n")
    _put(f"{d}/loadavg", f"{st[4]:.2f} {st[4]:.2f} {st[4]:.2f} 1/{max(1, len(pids))} 1\n")

    with open("/proc/cpuinfo") as f:
        blocks = [b for b in f.read().split("\n\n") if re.search(r"^processor", b, re.M)]
    _put(f"{d}/cpuinfo", "".join(re.sub(r"(?m)^(processor\s*:\s*)\d+", rf"\g<1>{i}", blocks[i % len(blocks)]) + "\n\n"
                                 for i in range(n)) if blocks else "".join(f"processor\t: {i}\n\n" for i in range(n)))
    for name in ("online", "present", "possible"):
        _put(f"{d}/{name}", f"0-{n - 1}\n" if n > 1 else "0\n")


def _dedi_df_sync(v, used_gb):
    """`df` (and neofetch's Disk line) show this VPS's own usage against its plan."""
    total = int(v["disk"]) * 1048576
    used = min(total, int(used_gb * 1048576))
    _put(f"{rootfs(v)}/etc/vps-df", f"{total} {used} {total - used} {used * 100 // total}\n")


DF_WRAPPER = r"""#!/bin/sh
# klyrocloud-dedi
read t u a p < /etc/vps-df
case " $* " in
  *" -"*h*) g() { awk -v k="$1" 'BEGIN{printf "%.1fG", k/1048576}'; }; t=$(g $t); u=$(g $u); a=$(g $a); h=Size ;;
  *) h=1K-blocks ;;
esac
echo "Filesystem $h Used Available Capacity Mounted on"
echo "/dev/root $t $u $a $p% /"
"""


def _dedi_setup_sync(v):
    """Install the df wrapper in dedi VPSes; remove it from others (a template may carry it)."""
    w = f"{rootfs(v)}/usr/local/bin/df"
    ours = os.path.isfile(w) and "klyrocloud-dedi" in open(w, errors="replace").read()
    if not is_dedi(v):
        if ours:
            os.remove(w)
        return
    open(w, "w").write(DF_WRAPPER)
    os.chmod(w, 0o755)
    if not os.path.exists(f"{rootfs(v)}/etc/vps-df"):
        _dedi_df_sync(v, 0)


def proot_cmd(v, *cmd, kill_on_exit=False):
    c = [PROOT] + ([] if NATIVE_HL else ["--link2symlink"]) + ["-0"]
    if kill_on_exit and KILL_ON_EXIT_OK:
        c.append("--kill-on-exit")
    up = uptime_file(v)
    if not os.path.exists(up):
        _write_uptime(v)
    # the VPS gets its OWN /proc/uptime (time since this VPS started), not the uptime of the machine that hosts the bot
    c += ["-r", rootfs(v), "-b", "/dev", "-b", "/proc", "-b", f"{up}:/proc/uptime", "-b", "/sys"]
    if is_dedi(v):
        if not os.path.isfile(f"{vdir(v)}/dedi/possible"):
            _dedi_write_sync(v)
        for name, target in DEDI_FILES.items():
            c += ["-b", f"{vdir(v)}/dedi/{name}:{target}"]
        if shutil.which("taskset"):                                    # really limits the VPS to its cores
            c = ["taskset", "-c", ",".join(map(str, dedi_cores(v)))] + c
    return c + ["-w", "/root", *cmd]


def uptime_file(v):
    return f"{vdir(v)}/proc.uptime"


def uptime_secs(v):
    """Seconds since this VPS was started (the creation counts as done when provisioning finishes - see provision())."""
    try:
        t0 = datetime.strptime(open(f"{vdir(v)}/started").read().strip()[:19], "%Y-%m-%dT%H:%M:%S")
        return max(0.0, (now() - t0).total_seconds())
    except (OSError, ValueError):
        return 0.0


def _write_uptime(v):
    """Write the VPS's private /proc/uptime file ("<uptime> <idle>"), atomically so readers never see a half file."""
    try:
        s = uptime_secs(v)
        os.makedirs(vdir(v), exist_ok=True)
        tmp = uptime_file(v) + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"{s:.2f} {s * max(1, int(v['cpu'] or 1)) * 0.9:.2f}\n")
        os.replace(tmp, uptime_file(v))
    except OSError:
        pass


def _reset_uptime_sync(v):
    """Uptime starts now (called when the VPS has finished being created)."""
    try:
        open(f"{vdir(v)}/started", "w").write(now().strftime("%Y-%m-%dT%H:%M:%S"))
    except OSError:
        pass
    _write_uptime(v)


def penv(v):
    # VPSBOT=<name> is inherited by every process inside the VPS -> that is how we find/kill them
    return {"HOME": "/root", "USER": "root", "LOGNAME": "root", "TERM": "xterm-256color", "LANG": "C.UTF-8",
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/root/.local/bin",
            "VPSBOT": cname(v), "HOSTNAME": hostname_of(v), "PROOT_NO_SECCOMP": "1", "DEBIAN_FRONTEND": "noninteractive",
            "PROOT_TMP_DIR": f"{vdir(v)}/tmp"}


def _scan_sync():
    found = {}
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            with open(f"/proc/{p}/environ", "rb") as f:
                env = f.read()
        except OSError:
            continue
        if b"VPSBOT=" not in env:
            continue
        for item in env.split(b"\0"):
            if item.startswith(b"VPSBOT="):
                found.setdefault(item[7:].decode(errors="replace"), []).append(int(p))
                break
    return found


_SCAN = [0.0, {}]


async def scan(max_age=1.5):
    """{vps-container-name: [pids]} for every live VPS process."""
    if time.time() - _SCAN[0] > max_age:
        _SCAN[1] = await asyncio.to_thread(_scan_sync)
        _SCAN[0] = time.time()
    return _SCAN[1]


def _stats_sync(pids):
    ticks = rss = 0
    for p in pids:
        try:
            with open(f"/proc/{p}/stat") as f:
                s = f.read().rsplit(")", 1)[1].split()
            ticks += int(s[11]) + int(s[12])
            with open(f"/proc/{p}/statm") as f:
                rss += int(f.read().split()[1]) * PAGE
        except (OSError, IndexError, ValueError):
            pass
    return ticks, rss


def _latest_tar(ver):
    best = None
    for fn in os.listdir(f"{DISK_DIR}/cache") if os.path.isdir(f"{DISK_DIR}/cache") else []:
        m = re.fullmatch(rf"ubuntu-base-([\d.]+)-base-{ARCH}\.tar\.gz", fn)
        if m and m.group(1).startswith(ver):
            k = tuple(int(x) for x in m.group(1).split("."))
            if not best or k > best[0]:
                best = (k, f"{DISK_DIR}/cache/{fn}")
    return best[1] if best else None


def _fetch_tar_sync(ver):
    cached = _latest_tar(ver)
    if cached:
        return cached
    base = f"https://cdimage.ubuntu.com/ubuntu-base/releases/{ver}/release/"
    html = urllib.request.urlopen(base, timeout=30).read().decode(errors="replace")
    names = set(re.findall(rf"ubuntu-base-[\d.]+-base-{ARCH}\.tar\.gz", html))
    if not names:
        raise RuntimeError(f"No ubuntu-base rootfs for {ver}/{ARCH} at {base}")
    name = max(names, key=lambda n: tuple(int(x) for x in re.findall(r"[\d.]+", n)[0].split(".")))
    os.makedirs(f"{DISK_DIR}/cache", exist_ok=True)
    dest = f"{DISK_DIR}/cache/{name}"
    urllib.request.urlretrieve(base + name, dest + ".part")
    os.replace(dest + ".part", dest)
    return dest


def hostname_of(v):
    try:
        h = v["hostname"]
    except (KeyError, IndexError):
        h = None
    return h or f"{HOST_SLUG}-{v['id']}"


def make_hostname(name, vid):
    u = re.sub(r"[^a-z0-9]", "", (name or "").lower())[:20] or "user"
    return f"{HOST_SLUG}-{u}-{vid}"


IDENT_BEGIN = "# >>> vps identity >>>"
IDENT_END = "# <<< vps identity <<<"
OLD_IDENT = ("# >>> expelhost identity >>>", "# <<< expelhost identity <<<")
OLD_IDENT2 = ("# >>> jazzspain identity >>>", "# <<< jazzspain identity <<<")   # removed automatically on upgrade


NEOFETCH_CONF = r"""# klyrocloud-managed
print_info() {
    info title
    info underline

    info "OS" distro
    prin "Host" "@HOST@"
    info "Kernel" kernel
    info "Uptime" uptime
    info "Packages" packages
    info "Shell" shell
    info "Terminal" term
    info "CPU" cpu
    info "GPU" gpu
    info "Memory" memory

    info cols
}
"""


_FF_UPTIME = ('{"type": "command", "key": "Uptime", "text": "awk \'{s=int($1); printf \\"%d days, %d hours, %d mins\\", s/86400, s%86400/3600, s%3600/60}\' /proc/uptime"}')


def _neofetch_sync(r, dedi=False):
    """neofetch/fastfetch would show the real hypervisor (KVM/QEMU) as 'Host' - show the brand instead."""
    d = f"{r}/root/.config/neofetch"
    f = f"{d}/config.conf"
    try:
        if os.path.exists(f) and "klyrocloud-managed" not in open(f, errors="replace").read():
            return                                   # the user made their own config: leave it alone
        os.makedirs(d, exist_ok=True)
        conf = NEOFETCH_CONF.replace("@HOST@", HOST_NAME.replace('"', ""))
        if dedi:
            conf = conf.replace('    info "Memory" memory\n', '    info "Memory" memory\n    info "Disk" disk\n')
        open(f, "w").write(conf)
    except OSError:
        pass
    try:
        ff = f"{r}/root/.config/fastfetch/config.jsonc"
        if not os.path.exists(ff) or "klyrocloud-managed" in open(ff, errors="replace").read():
            os.makedirs(f"{r}/root/.config/fastfetch", exist_ok=True)
            open(ff, "w").write('// klyrocloud-managed\n{\n  "modules": ["title", "separator", "os", {"type": "custom", "key": "Host", "format": "' + HOST_NAME.replace('"', "") + '"}, '
                                '"kernel", ' + _FF_UPTIME + ', "packages", "shell", "terminal", "cpu", "gpu", "memory"]\n}\n')
    except OSError:
        pass


def _identity_sync(v):
    """proot cannot change the kernel hostname, so the prompt, /etc/hostname and `hostname` are set inside the rootfs."""
    r, h = rootfs(v), hostname_of(v)
    os.makedirs(f"{r}/etc", exist_ok=True)
    os.makedirs(f"{r}/usr/local/bin", exist_ok=True)
    os.makedirs(f"{r}/root", exist_ok=True)
    open(f"{r}/etc/hostname", "w").write(h + "\n")
    open(f"{r}/etc/hosts", "w").write(f"127.0.0.1 localhost {h}\n::1 localhost\n")
    w = f"{r}/usr/local/bin/hostname"
    if os.path.lexists(w):
        os.remove(w)
    open(w, "w").write(f"#!/bin/sh\necho {h}\n")
    os.chmod(w, 0o755)
    block = (IDENT_BEGIN + "\nexport HOSTNAME=" + h + "\n"
             "case $- in *i*) PS1='${debian_chroot:+($debian_chroot)}\\u@" + h + ":\\w\\$ ';; esac\n" + IDENT_END + "\n")
    rc = f"{r}/root/.bashrc"
    try:
        txt = open(rc, errors="replace").read()
    except OSError:
        txt = ""
    for b_, e_ in ((IDENT_BEGIN, IDENT_END), OLD_IDENT, OLD_IDENT2):
        txt = re.sub(re.escape(b_) + r".*?" + re.escape(e_) + r"\n?", "", txt, flags=re.S)
    # "bash: lesspipe: command not found": the image's .bashrc calls lesspipe, which only exists once `less` is installed.
    # Guard every unguarded call, and keep a do-nothing stub on PATH until the real one is there.
    txt = \
        "\n".join(l if (l.lstrip().startswith("#") or "lesspipe" not in l or "command -v lesspipe" in l or "[ -x /usr/bin/lesspipe ]" in l)
                   else "command -v lesspipe >/dev/null 2>&1 && " + l.strip() for l in txt.split("\n"))
    open(rc, "w").write(txt.rstrip("\n") + "\n" + block)
    stub = f"{r}/usr/local/bin/lesspipe"
    if os.path.exists(f"{r}/usr/bin/lesspipe"):
        if os.path.lexists(stub):
            os.remove(stub)                          # the real lesspipe is installed now: drop the stub
    elif not os.path.lexists(stub):
        open(stub, "w").write("#!/bin/sh\nexit 0\n")
        os.chmod(stub, 0o755)
    _apt_tune_sync(r)
    _neofetch_sync(r, is_dedi(v))
    _dedi_setup_sync(v)


DPKG_WRAPPER = r"""#!/bin/sh
# klyrocloud-managed: dpkg wrapper for proot.
# A few packages (fonts, ghostscript, man-db ...) run post-install scripts that need real kernel features proot does not
# have, so dpkg ends with "Sub-process /usr/bin/dpkg returned an error code (1)". When that happens this wrapper skips
# the failing script of the half-configured package(s), finishes the configuration and reports success.
REAL=/usr/bin/dpkg
"$REAL" "$@"
rc=$?
[ "$rc" -eq 0 ] && exit 0
case " $* " in
  *" --configure "*|*" --unpack "*|*" -i "*|*" --install "*|*" --triggers-only "*|*" --pending "*) ;;
  *) exit "$rc" ;;
esac
[ -n "$KC_DPKG_HEAL" ] && exit "$rc"
export KC_DPKG_HEAL=1
tries=0
healed=0
while [ "$tries" -lt 6 ]; do
  tries=$((tries + 1))
  bad=$(dpkg-query --admindir="${KC_ADMINDIR:-/var/lib/dpkg}" -W -f='${db:Status-Abbrev}\t${Package}\n' 2>/dev/null |
        awk -F'\t' '{ s = substr($1, 2, 1) } s == "F" || s == "U" || s == "H" || s == "W" || s == "T" { print $2 }')
  if [ -z "$bad" ]; then
    [ "$healed" -eq 1 ] && { echo "note: a post-install script failed under proot and was skipped" >&2; exit 0; }
    exit "$rc"                                   # nothing half-configured: this is a different failure, report it as is
  fi
  healed=1
  for p in $bad; do
    for f in "${KC_ADMINDIR:-/var/lib/dpkg}/info/$p".postinst "${KC_ADMINDIR:-/var/lib/dpkg}/info/$p":*.postinst \
             "${KC_ADMINDIR:-/var/lib/dpkg}/info/$p".prerm "${KC_ADMINDIR:-/var/lib/dpkg}/info/$p":*.prerm \
             "${KC_ADMINDIR:-/var/lib/dpkg}/info/$p".postrm "${KC_ADMINDIR:-/var/lib/dpkg}/info/$p":*.postrm; do
      [ -f "$f" ] || continue
      [ -f "$f.kc-orig" ] || cp -p "$f" "$f.kc-orig"
      printf '#!/bin/sh\nexit 0\n' > "$f"
      chmod 755 "$f"
    done
  done
  "$REAL" --admindir="${KC_ADMINDIR:-/var/lib/dpkg}" --force-confdef --force-confold --configure -a >/dev/null 2>&1
done
exit "$rc"
"""


def _apt_tune_sync(r):
    """apt/dpkg inside proot: no 'recommended' extras (neofetch pulls in ghostscript/imagemagick...) + a dpkg that survives
    post-install scripts which proot cannot run ('E: Sub-process /usr/bin/dpkg returned an error code (1)')."""
    try:
        os.makedirs(f"{r}/etc/apt/apt.conf.d", exist_ok=True)
        os.makedirs(f"{r}/usr/local/bin", exist_ok=True)
        w = f"{r}/usr/local/bin/dpkg"
        if os.path.lexists(w):
            os.remove(w)
        open(w, "w").write(DPKG_WRAPPER)
        os.chmod(w, 0o755)
        open(f"{r}/etc/apt/apt.conf.d/98proot-tune", "w").write(
            'APT::Install-Recommends "false";\nAPT::Install-Suggests "false";\nDir::Bin::dpkg "/usr/local/bin/dpkg";\n')
    except OSError:
        pass


def _heal_dpkg_sync(v):
    """Restore /var/lib/dpkg/status if it vanished (apt: 'flAbsPath on /var/lib/dpkg/status failed')."""
    r = rootfs(v)
    d = f"{r}/var/lib/dpkg"
    st = f"{d}/status"
    if not os.path.isdir(d):
        return False
    if os.path.exists(st) and os.path.getsize(st) > 0:
        return False
    if os.path.lexists(st):
        os.remove(st)
    for src in (f"{d}/status-old", f"{r}/var/backups/dpkg.status.0"):
        try:
            if os.path.isfile(src) and os.path.getsize(src) > 0:
                shutil.copyfile(src, st)
                log.warning("restored dpkg status of %s from %s", v["id"], os.path.basename(src))
                return True
        except OSError:
            pass
    try:   # last resort: the pristine status file from the cached ubuntu-base tarball
        tb = _latest_tar(v["image"].split(":")[1])
        if tb:
            with tarfile.open(tb) as t:
                for name in ("./var/lib/dpkg/status", "var/lib/dpkg/status"):
                    try:
                        m = t.getmember(name)
                    except KeyError:
                        continue
                    with t.extractfile(m) as src, open(st, "wb") as out:
                        shutil.copyfileobj(src, out)
                    log.warning("restored dpkg status of %s from base tarball", v["id"])
                    return True
    except Exception:
        log.exception("tarball dpkg restore failed")
    open(st, "w").close()
    log.warning("created empty dpkg status for %s", v["id"])
    return True


def _prepare_sync(v):
    if os.path.isdir(rootfs(v)):
        _heal_dpkg_sync(v)
        _identity_sync(v)


def _configure_sync(v):
    r, n = rootfs(v), cname(v)
    os.makedirs(f"{vdir(v)}/tmp", exist_ok=True)
    for sub in ("dev", "proc", "sys", "root", "home", "tmp"):
        os.makedirs(f"{r}/{sub}", exist_ok=True)
    rc = f"{r}/etc/resolv.conf"
    if os.path.lexists(rc):
        os.remove(rc)
    open(rc, "w").write("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")
    _identity_sync(v)
    os.makedirs(f"{r}/etc/apt/apt.conf.d", exist_ok=True)
    open(f"{r}/etc/apt/apt.conf.d/99proot", "w").write('APT::Sandbox::User "root";\nAcquire::Retries "3";\n')
    os.makedirs(f"{r}/etc/dpkg/dpkg.cfg.d", exist_ok=True)
    open(f"{r}/etc/dpkg/dpkg.cfg.d/99proot", "w").write("force-unsafe-io\n")
    os.makedirs(f"{r}/usr/sbin", exist_ok=True)
    open(f"{r}/usr/sbin/policy-rc.d", "w").write("#!/bin/sh\nexit 101\n")
    os.chmod(f"{r}/usr/sbin/policy-rc.d", 0o755)


SETUP_SH = r"""
export DEBIAN_FRONTEND=noninteractive DEBCONF_NONINTERACTIVE_SEEN=true
LOG=/tmp/setup.log
: >"$LOG"
# probe: can this filesystem/proot make hard links? (dpkg needs it for status-old)
touch /tmp/.hl_a 2>/dev/null; rm -f /tmp/.hl_b
ln /tmp/.hl_a /tmp/.hl_b 2>>"$LOG" || echo "SETUP_NOTE:hardlink-in-/tmp-failed" >&2
rm -f /tmp/.hl_a /tmp/.hl_b
heal() {
  if [ ! -s /var/lib/dpkg/status ]; then
    rm -f /var/lib/dpkg/status
    if [ -s /var/lib/dpkg/status-old ]; then cp -f /var/lib/dpkg/status-old /var/lib/dpkg/status; else : > /var/lib/dpkg/status; fi
  fi
}
heal
APT="apt-get -y -qq -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -o APT::Install-Recommends=false -o Acquire::Languages=none -o Acquire::Retries=3"
PKGS="ca-certificates curl wget sudo nano less git tmux procps iputils-ping net-tools bsdutils"
{
  heal
  apt-get update -qq || apt-get update -qq
  # fast path: everything in ONE apt run (one dependency solve, one dpkg pass)
  if ! $APT install $PKGS; then
    # slow path: something broke - repair and install one by one so a single bad package can't take the rest down
    heal
    dpkg --configure -a || true
    $APT -f install || true
    for p in $PKGS; do
      heal
      if ! $APT install $p; then
        heal
        dpkg --configure -a || true
        $APT -f install || true
        $APT install $p || echo "SETUP_FAILED:$p"
      fi
    done
  fi
  heal
  apt-get clean
  rm -rf /var/lib/apt/lists/*     # drop the package index: users run "apt update" themselves
} >>"$LOG" 2>&1
grep -h '^SETUP_FAILED:' "$LOG" >&2
exit 0
"""


SSHX_SH = r'''
export PATH="$PATH:/root/.local/bin:/usr/local/bin"
export DEBIAN_FRONTEND=noninteractive
LOG=@LOG@
command -v sshx >/dev/null 2>&1 || { echo "sshx install failed: binary missing" >&2; exit 2; }
if command -v script >/dev/null 2>&1; then
  setsid nohup script -qfc "sshx -q" "$LOG" </dev/null >/dev/null 2>&1 &
else
  setsid nohup sshx -q </dev/null >"$LOG" 2>&1 &
fi
for i in $(seq 1 40); do
  L=$(grep -aoE 'https://sshx\.io/s/[A-Za-z0-9_#=-]+' "$LOG" 2>/dev/null | head -n1)
  if [ -n "$L" ]; then echo "$L"; exit 0; fi
  sleep 1
done
echo "timed out waiting for sshx" >&2; exit 1
'''


async def stop_vps(v):
    n = cname(v)
    await close_console(v)
    pids = (await scan(0)).get(n, [])
    for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
        for p in pids:
            try:
                os.kill(p, sig)
            except OSError:
                pass
        for _ in range(wait * 5):
            await asyncio.sleep(0.2)
            pids = (await scan(0)).get(n, [])
            if not pids:
                break
        if not pids:
            break
    KEEP.pop(n, None)
    CPU_PREV.pop(v["id"], None)


async def start_vps(v):
    n = cname(v)
    await asyncio.to_thread(_prepare_sync, v)
    if (await scan(0)).get(n):
        return
    if not os.path.isdir(rootfs(v)):
        raise RuntimeError("VPS files are missing - use Reinstall.")
    os.makedirs(f"{vdir(v)}/tmp", exist_ok=True)
    open(f"{vdir(v)}/started", "w").write(now().strftime("%Y-%m-%dT%H:%M:%S"))
    _write_uptime(v)
    logf = open(f"{vdir(v)}/proot.log", "ab")
    p = await asyncio.create_subprocess_exec(*proot_cmd(v, "/bin/sleep", "infinity", kill_on_exit=True), env=penv(v),
                                             stdin=asyncio.subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True)
    logf.close()
    KEEP[n] = p
    await asyncio.sleep(1.5)
    if p.returncode is not None:
        tail = open(f"{vdir(v)}/proot.log", errors="replace").read()[-400:]
        raise RuntimeError(f"proot exited immediately: {tail}")
    _SCAN[0] = 0
    ex("UPDATE vps SET up=1 WHERE id=?", v["id"])


async def destroy(v):
    for c in (INFO_CACHE, DISK_CACHE, HIST):
        c.pop(v["id"], None)
    await stop_vps(v)
    await run("rm", "-rf", vdir(v), timeout=600)


def _setup_warning(v, rc, stderr):
    """Summarise the real cause of a package-setup problem (ignores harmless debconf noise)."""
    failed = re.findall(r"SETUP_FAILED:(\S+)", stderr or "")
    notes = re.findall(r"SETUP_NOTE:(\S+)", stderr or "")
    log = ""
    try:
        log = open(f"{rootfs(v)}/tmp/setup.log", errors="replace").read()
    except OSError:
        pass
    noise = ("debconf:", "apt-utils", "dpkg-preconfigure", "Selecting previously", "Reading ", "Building ")
    lines = [l for l in log.splitlines()
             if re.search(r"(^E:|error processing|returned an error|dpkg: error|failed|Errors were)", l, re.I)
             and not any(n in l for n in noise)]
    if not failed and not lines and not notes:
        return ""
    msg = "Package setup had issues"
    if failed:
        msg += " (could not install: " + ", ".join(failed) + ")"
    if lines:
        msg += ": " + " | ".join(lines[-3:])[:300]
    if notes:
        msg += "\nProbe: " + ", ".join(notes)
    return msg + "\nFull log: `/tmp/setup.log` inside the VPS."


# ── ready-made templates: apt runs only for the first VPS of each Ubuntu version, later ones just unpack the result ──
def _template_path(ver):
    key = hashlib.sha256(SETUP_SH.encode()).hexdigest()[:10]     # a changed package list builds a new template
    return f"{DISK_DIR}/cache/template-{ver}-{ARCH}-{key}.tar.gz"


def _flatten_l2s(r):
    """proot --link2symlink fakes hard links with symlinks holding this VPS's host path. A copy of the rootfs would
    point back into this VPS, so turn them into real files first."""
    links, helpers = [], []
    for d, dirs, files in os.walk(r):
        for name in dirs + files:
            p = f"{d}/{name}"
            if name.startswith(".l2s."):
                helpers.append(p)
            elif os.path.islink(p) and os.path.basename(os.readlink(p)).startswith(".l2s."):
                links.append(p)
    for p in links:
        real = os.path.realpath(p)
        if os.path.isfile(real):
            os.remove(p)
            shutil.copy2(real, p)
    for p in helpers:
        os.remove(p)


def _save_template_sync(v, ver):
    """Save a freshly set up (never started, so no user data) rootfs as the template."""
    dest = _template_path(ver)
    part = f"{dest}.{v['id']}.part"
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _flatten_l2s(rootfs(v))
        with tarfile.open(part, "w:gz", compresslevel=1) as t:
            t.add(rootfs(v), arcname=".",
                  filter=lambda m: None if m.name.startswith(("./tmp/", "./dev/", "./proc/", "./sys/")) else m)
        os.replace(part, dest)
        log.info("saved VPS template %s", dest)
    except Exception:
        log.warning("could not save the VPS template (the next VPS will be set up the slow way)", exc_info=True)
        if os.path.exists(part):
            os.remove(part)


async def provision(v, progress, fresh=True):
    """Download Ubuntu rootfs, unpack, configure, start and install tools. Returns a warning string or ''."""
    if not fresh:
        await progress("🧹 Wiping old system…")
        await destroy(v)
    ver = v["image"].split(":")[1]
    await progress(f"📥 Getting Ubuntu {ver} rootfs (first time downloads it)…")
    template = _template_path(ver)
    ready = os.path.isfile(template)
    tarball = template if ready else await asyncio.to_thread(_fetch_tar_sync, ver)
    await progress("📦 Unpacking system…")
    os.makedirs(rootfs(v), exist_ok=True)
    rc, _, e = await run("tar", "--exclude=./dev/*", "--exclude=dev/*", "-xzf", tarball, "-C", rootfs(v), timeout=900)
    if rc not in (0, 1):
        raise RuntimeError(f"unpack failed: {e[-500:]}")
    await asyncio.to_thread(_configure_sync, v)
    ex("UPDATE vps SET mode='proot' WHERE id=?", v["id"])
    v = get_vps(v["id"])
    await progress("⚙️ Finishing setup…" if ready else "⚙️ Installing packages & SSHX (first VPS only, takes a few minutes)…")
    sshx_t = asyncio.create_task(asyncio.to_thread(_ensure_sshx_sync, v))        # SSHX copied from the host cache while apt runs
    rc, e = 0, ""
    if not ready:
        rc, _, e = await run(*proot_cmd(v, "/bin/bash", "-c", SETUP_SH, kill_on_exit=True), timeout=1500, env=penv(v))
    try:
        await sshx_t
    except Exception:
        log.warning("sshx pre-install failed (it will be retried on first use)", exc_info=True)
    if not ready and rc == 0 and "SETUP_FAILED:" not in (e or ""):
        await asyncio.to_thread(_save_template_sync, v, ver)
    await start_vps(v)
    await asyncio.to_thread(_reset_uptime_sync, v)          # creation is complete -> the VPS uptime starts NOW
    return "" if ready else await asyncio.to_thread(_setup_warning, v, rc, e)


async def lifecycle(v, action):
    INFO_CACHE.pop(v["id"], None)
    try:
        if action in ("stop", "restart"):
            await stop_vps(v)
            ex("UPDATE vps SET up=0 WHERE id=?", v["id"])
        if action in ("start", "restart"):
            await start_vps(v)
        poke()
        return True, ""
    except Exception as e:
        return False, str(e)


INFO_CACHE, DISK_CACHE, HIST = {}, {}, {}
_sem = None


def sem():
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(4)
    return _sem


_INFO_BUSY = set()


async def _info_refresh(v):
    try:
        async with sem():
            d = await _info(v)
        INFO_CACHE[v["id"]] = (time.time(), d)
    except Exception:
        log.debug("info refresh failed", exc_info=True)
    finally:
        _INFO_BUSY.discard(v["id"])


async def info(v):
    """Cached VPS stats. Stale data is returned instantly while a refresh runs in the background,
    so the live panel can redraw on a steady 1-second beat (the uptime timer is computed fresh on every draw)."""
    c = INFO_CACHE.get(v["id"])
    if c:
        if time.time() - c[0] >= 2 and v["id"] not in _INFO_BUSY:
            _INFO_BUSY.add(v["id"])
            asyncio.create_task(_info_refresh(v))
        if time.time() - c[0] < 15:
            return c[1]
    async with sem():
        d = await _info(v)
    INFO_CACHE[v["id"]] = (time.time(), d)
    return d


async def _tcp_ping():
    t0 = time.perf_counter()
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection("1.1.1.1", 443), 1.5)
        w.close()
        return (time.perf_counter() - t0) * 1000
    except Exception:
        return None


async def _info(v):
    n = cname(v)
    t0 = time.perf_counter()
    procs = await scan()
    node_ms = (time.perf_counter() - t0) * 1000
    if not os.path.isdir(rootfs(v)):
        return {"state": "missing", "node_ms": node_ms}
    pids = procs.get(n)
    if not pids:
        return {"state": "exited", "cpu": 0.0, "ram": 0.0, "disk": None, "net": None, "ping": None, "node_ms": node_ms}
    try:
        started = open(f"{vdir(v)}/started").read().strip()
    except OSError:
        started = ""
    d = {"state": "running", "started": started, "cpu": 0.0, "ram": 0.0, "disk": None, "net": None, "ping": None, "node_ms": node_ms}
    ticks, rss = await asyncio.to_thread(_stats_sync, pids)
    d["ram"] = rss / 1048576
    tnow = time.time()
    prev = CPU_PREV.get(v["id"])
    if prev and tnow > prev[0] and ticks >= prev[1]:
        d["cpu"] = (ticks - prev[1]) / CLK / (tnow - prev[0]) * 100
    CPU_PREV[v["id"]] = (tnow, ticks)
    d["ping"] = await _tcp_ping()
    ts, val = DISK_CACHE.get(v["id"], (0, None))
    if time.time() - ts > 30:
        rc, o, _ = await run("du", "-sk", rootfs(v), timeout=60)
        if rc == 0 and o.split()[:1] and o.split()[0].isdigit():
            val = int(o.split()[0]) / 1048576
        DISK_CACHE[v["id"]] = (time.time(), val)
    d["disk"] = val
    return d


async def sshx_link(v):
    n = cname(v)
    try:
        await asyncio.to_thread(_ensure_sshx_sync, v)
    except Exception as e:
        raise RuntimeError(f"sshx install failed: could not download sshx ({e})")
    tag = secrets.token_hex(4)
    out_path = f"{vdir(v)}/tmp/sshx_out_{tag}.log"
    script = SSHX_SH.replace("@LOG@", f"/tmp/sshx_{tag}.log")
    out = open(out_path, "wb")
    # no --kill-on-exit here: sshx must keep running after this helper shell exits
    p = await asyncio.create_subprocess_exec(*proot_cmd(v, "/bin/bash", "-c", script), env=penv(v),
                                             stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
    out.close()
    KEEP[f"{n}-sshx-{tag}"] = p
    link = None
    for _ in range(120):
        await asyncio.sleep(1)
        try:
            txt = open(out_path, errors="replace").read()
        except OSError:
            txt = ""
        m = re.search(r"https://sshx\.io/s/[A-Za-z0-9_#=-]+", txt)
        if m:
            link = m.group(0)
            break
        if "sshx install failed" in txt or "timed out waiting" in txt:
            break
    try:
        os.remove(out_path)
    except OSError:
        pass
    if not link:
        raise RuntimeError(txt.strip()[-300:] or "no link returned")
    return link

# ───────────────────────────── web console (ttyd + tunnel) ─────────────────────────────
# Works in a plain Docker container: no apt, no curl, no privileges. Static binaries are downloaded by the BOT
# (host side), ttyd runs inside the VPS, and a tunnel (Cloudflare quick tunnel, then Pinggy) exposes it over HTTPS.
BIN_DIR = f"{DISK_DIR}/cache/bin"
_UA = {"User-Agent": "Mozilla/5.0 (vpsbot)"}
BIN_SRC = {
    "ttyd": {"amd64": "https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.x86_64",
             "arm64": "https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.aarch64"},
    "cloudflared": {"amd64": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
                    "arm64": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64"},
}
SSHX_SRC = {"amd64": "https://s3.amazonaws.com/sshx/sshx-x86_64-unknown-linux-musl.tar.gz",
            "arm64": "https://s3.amazonaws.com/sshx/sshx-aarch64-unknown-linux-musl.tar.gz"}
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CONSOLES = {}      # cname -> list of processes (ttyd + tunnel) of the current web console


def _download(url, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=180) as r, open(dest + ".part", "wb") as f:
        shutil.copyfileobj(r, f)
    os.replace(dest + ".part", dest)


def _host_bin_sync(name):
    path = f"{BIN_DIR}/{name}"
    if not os.path.isfile(path):
        url = BIN_SRC[name].get(ARCH)
        if not url:
            raise RuntimeError(f"no {name} build for {ARCH}")
        _download(url, path)
    os.chmod(path, 0o755)
    return path


def _vps_bin_sync(v, name):
    src = _host_bin_sync(name)
    dst = f"{rootfs(v)}/usr/local/bin/{name}"
    if not os.path.isfile(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
    os.chmod(dst, 0o755)
    return dst


def _ensure_sshx_sync(v):
    dst = f"{rootfs(v)}/usr/local/bin/sshx"
    if os.path.isfile(dst):
        return
    url = SSHX_SRC.get(ARCH)
    if not url:
        raise RuntimeError(f"no sshx build for {ARCH}")
    tgz = f"{BIN_DIR}/sshx.tar.gz"
    if not os.path.isfile(tgz):
        _download(url, tgz)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with tarfile.open(tgz) as t:
        m = next((m for m in t.getmembers() if m.isfile() and os.path.basename(m.name) == "sshx"), None)
        if not m:
            raise RuntimeError("sshx archive has no binary")
        with t.extractfile(m) as src, open(dst, "wb") as out:
            shutil.copyfileobj(src, out)
    os.chmod(dst, 0o755)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _kill_proc(p):
    if p is None or p.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                p.send_signal(sig)
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(p.wait(), 3)
            return
        except asyncio.TimeoutError:
            continue


async def close_console(v):
    for p in CONSOLES.pop(cname(v), []):
        await _kill_proc(p)


async def _spawn_tunnel(cmd, pattern, log_path, wait=45):
    out = open(log_path, "wb")
    p = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out,
                                             start_new_session=True)
    out.close()
    txt = ""
    for _ in range(int(wait * 2)):
        await asyncio.sleep(0.5)
        try:
            txt = ANSI_RE.sub("", open(log_path, errors="replace").read())
        except OSError:
            txt = ""
        m = re.search(pattern, txt)
        if m:
            return p, m.group(0), txt
        if p.returncode is not None:
            break
    return p, None, txt


async def console_link(v):
    """Start a password-protected web terminal for the VPS and return {'url','user','pw','via'}."""
    n = cname(v)
    await close_console(v)
    try:
        await asyncio.to_thread(_vps_bin_sync, v, "ttyd")
    except Exception as e:
        raise RuntimeError(f"could not download ttyd: {e}")
    os.makedirs(f"{vdir(v)}/tmp", exist_ok=True)
    port, user, pw = _free_port(), "vps", secrets.token_urlsafe(9)
    tlog = f"{vdir(v)}/tmp/ttyd.log"
    lf = open(tlog, "wb")
    ttyd = await asyncio.create_subprocess_exec(
        *proot_cmd(v, "/usr/local/bin/ttyd", "-W", "-i", "lo", "-p", str(port), "-c", f"{user}:{pw}", "/bin/bash", "-l",
                   kill_on_exit=True),
        env=penv(v), stdin=asyncio.subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True)
    lf.close()
    procs = [ttyd]
    up = False
    for _ in range(40):
        await asyncio.sleep(0.25)
        if ttyd.returncode is not None:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                up = True
                break
        except OSError:
            pass
    if not up:
        tail = ANSI_RE.sub("", open(tlog, errors="replace").read())[-250:]
        await _kill_proc(ttyd)
        raise RuntimeError(f"web terminal did not start: {tail or 'no output'}")

    errors, url, via = [], None, None
    try:   # 1) Cloudflare quick tunnel (HTTPS, no account)
        cf = await asyncio.to_thread(_host_bin_sync, "cloudflared")
        p, u, txt = await _spawn_tunnel([cf, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate",
                                         "--protocol", "http2"], r"https://[a-z0-9-]+\.trycloudflare\.com",
                                        f"{vdir(v)}/tmp/cf.log", 45)
        if u:
            procs.append(p)
            url, via = u, "Cloudflare"
        else:
            await _kill_proc(p)
            errors.append("cloudflare: " + (txt.strip().splitlines() or ["no url"])[-1][:120])
    except Exception as e:
        errors.append(f"cloudflare: {e}"[:150])
    if not url:   # 2) Pinggy (needs an ssh client on the bot's machine)
        if shutil.which("ssh"):
            p, u, txt = await _spawn_tunnel(
                ["ssh", "-p", "443", f"-R0:127.0.0.1:{port}", "-o", "StrictHostKeyChecking=no",
                 "-o", "UserKnownHostsFile=/dev/null", "-o", "ServerAliveInterval=30",
                 "-o", "ExitOnForwardFailure=yes", "a.pinggy.io"],
                r"https://[A-Za-z0-9.-]+\.pinggy\.link", f"{vdir(v)}/tmp/pinggy.log", 30)
            if u:
                procs.append(p)
                url, via = u, "Pinggy"
            else:
                await _kill_proc(p)
                errors.append("pinggy: " + (txt.strip().splitlines() or ["no url"])[-1][:120])
        else:
            errors.append("pinggy: no ssh client on the bot machine (apt install openssh-client)")
    if not url:
        await _kill_proc(ttyd)
        raise RuntimeError("no tunnel could start - " + " | ".join(errors))
    CONSOLES[n] = procs
    return {"url": url, "user": user, "pw": pw, "via": via}



# ───────────────────────────── animated GIF assets ─────────────────────────────
# Generated once with Pillow into ./assets (set ASSET_DIR to move it). Drop your own online.gif / success.gif ...
# into that folder and the bot uses yours instead. No Pillow? The bot still works, just without the GIFs.
ASSET_DIR = os.getenv("ASSET_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets"))
GIF_NAMES = ("online", "success")        # the only two GIFs the bot uses: hosting radar + tick


def gif_path(name):
    return os.path.join(ASSET_DIR, f"{name}.gif")


def gif_exists(name):
    return os.path.isfile(gif_path(name))


def gif_file(name):
    """A fresh discord.File for assets/<name>.gif (or None when the GIF doesn't exist)."""
    return discord.File(gif_path(name), filename=f"{name}.gif") if gif_exists(name) else None


def _make_assets():
    if all(gif_exists(n) for n in GIF_NAMES):
        return
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        log.warning("Pillow is not installed -> animated GIFs are off. Run: pip install pillow")
        return
    import math
    os.makedirs(ASSET_DIR, exist_ok=True)
    RS = getattr(Image, "Resampling", Image)
    BG, LIME_C, RED_C, GRAY_C, PALE = (10, 10, 10), (198, 255, 59), (255, 71, 87), (140, 146, 158), (248, 255, 205)

    def mix(a, b, t):
        t = min(max(t, 0.0), 1.0)
        return tuple(int(a[k] + (b[k] - a[k]) * t) for k in range(3))

    def save(frames, name, ms):
        frames[0].save(gif_path(name), save_all=True, append_images=frames[1:], duration=ms, loop=0, disposal=1)

    # ---------- 128x128 status tiles ----------
    def server_icon(d, c, S, col, k, on=True):
        w, h, gap = 42 * S, 15 * S, 5 * S
        for row in range(2):
            y0 = c - h - gap // 2 + row * (h + gap)
            d.rounded_rectangle([c - w // 2, y0, c + w // 2, y0 + h], radius=3 * S, fill=mix(BG, col, 0.12), outline=col, width=int(1.7 * S))
            for n in range(3):
                lit = on and ((k // 2 + row + n) % 3 == 0)
                lx, ly, r = c - w // 2 + (8 + n * 7) * S, y0 + h // 2, 2 * S
                d.ellipse([lx - r, ly - r, lx + r, ly + r], fill=col if lit else mix(BG, col, 0.22))
            d.line([c + w // 2 - 17 * S, y0 + h // 2, c + w // 2 - 6 * S, y0 + h // 2], fill=mix(BG, col, 0.55), width=int(1.5 * S))

    def tile(name, kind, col, n, ms):
        S, W = 3, 128 * 3
        c, frames = W // 2, []
        for k in range(n):
            t = k / n
            im = Image.new("RGB", (W, W), BG)
            d = ImageDraw.Draw(im)
            if kind == "online":                       # radar pulses + blinking server
                for j in range(3):
                    tt = (t + j / 3) % 1
                    r = (22 + 38 * tt) * S
                    d.ellipse([c - r, c - r, c + r, c + r], outline=mix(BG, col, (1 - tt) * 0.9), width=int(2.2 * S))
                server_icon(d, c, S, col, k)
            else:                                      # slow breathing ring
                br = 0.5 + 0.5 * math.sin(t * 2 * math.pi)
                r = (44 + 3 * br) * S
                d.ellipse([c - r, c - r, c + r, c + r], outline=mix(BG, col, 0.25 + 0.5 * br), width=int(2.4 * S))
                if kind == "offline":                  # power symbol
                    rr = 17 * S
                    d.arc([c - rr, c - rr, c + rr, c + rr], start=-65, end=245, fill=col, width=int(4 * S))
                    d.line([c, c - 24 * S, c, c - 4 * S], fill=col, width=int(4 * S))
                    for px, py in ((c, c - 24 * S), (c, c - 4 * S)):
                        d.ellipse([px - 2 * S, py - 2 * S, px + 2 * S, py + 2 * S], fill=col)
                else:                                  # missing: warning triangle
                    d.polygon([(c, c - 24 * S), (c + 27 * S, c + 20 * S), (c - 27 * S, c + 20 * S)], outline=col, width=int(3.5 * S))
                    d.line([c, c - 8 * S, c, c + 6 * S], fill=col, width=int(4 * S))
                    d.ellipse([c - 2.4 * S, c + 11 * S, c + 2.4 * S, c + 16 * S], fill=col)
            frames.append(im.resize((128, 128), RS.LANCZOS))
        save(frames, name, ms)

    def success():
        S, W, N = 3, 128 * 3, 34
        c, frames, dur = W // 2, [], []
        pts = [(-20 * S, 2 * S), (-7 * S, 15 * S), (22 * S, -14 * S)]
        seg = [math.dist(pts[0], pts[1]), math.dist(pts[1], pts[2])]
        for k in range(N):
            im = Image.new("RGB", (W, W), BG)
            d = ImageDraw.Draw(im)
            ring = min(1.0, k / 12)
            r = 40 * S
            if ring > 0:
                d.arc([c - r, c - r, c + r, c + r], start=-90, end=-90 + 360 * ring, fill=LIME_C, width=int(4 * S))
            chk = min(1.0, max(0.0, (k - 9) / 10))
            if chk > 0:
                run, last = chk * sum(seg), pts[0]
                for a, b, ln in ((pts[0], pts[1], seg[0]), (pts[1], pts[2], seg[1])):
                    take = min(run, ln)
                    if take <= 0:
                        break
                    end = (a[0] + (b[0] - a[0]) * take / ln, a[1] + (b[1] - a[1]) * take / ln)
                    d.line([(c + a[0], c + a[1]), (c + end[0], c + end[1])], fill=LIME_C, width=int(6 * S))
                    for px, py in ((a[0], a[1]), end):
                        d.ellipse([c + px - 3 * S, c + py - 3 * S, c + px + 3 * S, c + py + 3 * S], fill=LIME_C)
                    run -= take
            if k >= 20:
                tt = (k - 20) / 13
                rr = (40 + 14 * tt) * S
                d.ellipse([c - rr, c - rr, c + rr, c + rr], outline=mix(BG, LIME_C, (1 - tt) * 0.7), width=int(2 * S))
            frames.append(im.resize((128, 128), RS.LANCZOS))
            dur.append(900 if k == N - 1 else 45)
        save(frames, "success", dur)

    for name, fn in (("online", lambda: tile("online", "online", LIME_C, 24, 60)), ("success", success)):
        if not gif_exists(name):
            try:
                fn()
                log.info("generated assets/%s.gif", name)
            except Exception:
                log.exception("could not generate %s.gif", name)


# ───────────────────────────── animated icons (custom animated emoji) ─────────────────────────────
# Every emoji the bot shows - in embeds, buttons and dropdowns - is swapped for a custom ANIMATED Discord emoji drawn
# by icon_art.py (lime / teal brand style). The bot makes them itself on the first start and uploads them as
# *application emojis* (they belong to the bot, so they work in every server and in DMs); later starts re-use them.
# No Pillow / no icon_art.py / old discord.py? The bot still works and simply shows the normal static emoji.
try:
    import icon_art
    ICON_CPS = list(icon_art.ICONS)
    ICON_PREFIX = icon_art.VERSION + "_"
except Exception:
    icon_art, ICON_CPS, ICON_PREFIX = None, [], "jz_"
ICONS = {}                         # first code point (hex) -> "<a:jz1_xxxx:id>", filled by load_icons()
_ICON_RE = re.compile("[" + "".join(chr(int(cp, 16)) for cp in ICON_CPS) + "]\ufe0f?") if ICON_CPS else re.compile(r"(?!)")
_CODE_RE = re.compile(r"(```.*?```|`[^`\n]*`)", re.S)        # custom emoji do not render inside code - leave those alone


async def load_icons():
    """Make sure every animated icon exists as an application emoji, then remember its <a:name:id>."""
    if not icon_art:
        log.warning("icon_art.py / Pillow not available -> normal emoji are used. Keep icon_art.py next to the bot and run: pip install pillow")
        return
    if not hasattr(bot, "create_application_emoji"):
        log.warning("discord.py is too old for animated icons (needs >= 2.5) -> normal emoji are used. Run: pip install -U discord.py")
        return
    try:
        have = {e.name: e for e in await bot.fetch_application_emojis()}
    except Exception:
        log.warning("could not read the bot's emojis -> normal emoji are used", exc_info=True)
        return
    for name, e in have.items():                    # icons from an older artwork version: remove them to free the slots
        if re.fullmatch(r"(kc|jz\d*)_[0-9a-f]{2,6}", name) and not name.startswith(ICON_PREFIX):
            try:
                await e.delete()
            except Exception:
                pass
    todo = []
    for cp in ICON_CPS:
        e = have.get(ICON_PREFIX + cp)
        if e is not None and e.animated:
            ICONS[cp] = str(e)
        else:
            todo.append(cp)
    made = 0
    for cp in todo:
        try:
            data = await asyncio.to_thread(icon_art.gif, cp)
            ICONS[cp] = str(await bot.create_application_emoji(name=ICON_PREFIX + cp, image=data))
            made += 1
            await asyncio.sleep(0.4)                    # be gentle with the rate limit
        except Exception:
            log.warning("could not create animated icon %s", cp, exc_info=True)
    log.info("animated icons: %d ready (%d new)", len(ICONS), made)


def emojify(text):
    """Swap every known emoji in `text` for its animated version (code spans/blocks are left untouched)."""
    if not text or not ICONS or not isinstance(text, str):
        return text
    parts = _CODE_RE.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = _ICON_RE.sub(lambda m: ICONS.get(f"{ord(m.group(0)[0]):x}", m.group(0)), parts[i])
    return "".join(parts)


class Embed(discord.Embed):
    """discord.Embed that shows animated icons: title, description and fields are emojified when the embed is sent.
    (Discord does not render custom emoji in the footer / author line, so those keep plain text.)"""
    def to_dict(self):
        d = super().to_dict()
        for k in ("title", "description"):
            if k in d:
                d[k] = emojify(d[k])
        if d.get("fields"):
            d["fields"] = [dict(f, name=emojify(f.get("name")), value=emojify(f.get("value"))) for f in d["fields"]]
        return d


def animate_view(view):
    """Give every button / dropdown option of `view` its animated emoji (call at the end of the view's __init__)."""
    def swap(em):
        if em is None or getattr(em, "id", None) is not None or not ICONS:
            return em
        m = _ICON_RE.match(em.name or "")
        return discord.PartialEmoji.from_str(ICONS[f"{ord(m.group(0)[0]):x}"]) if m and f"{ord(m.group(0)[0]):x}" in ICONS else em
    for c in view.children:
        if isinstance(c, discord.ui.Button):
            c.emoji = swap(c.emoji)
        elif isinstance(c, discord.ui.Select):
            for o in c.options:
                o.emoji = swap(o.emoji)
    return view



# ───────────────────────────── theme & formatting ─────────────────────────────
LIME, LIME2, RED, AMBER, GRAY = 0xC6FF3B, 0xA6E22E, 0xFF4757, 0xFFB84D, 0x6B7280
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPARK = "▁▂▃▄▅▆▇█"
PART = " ▏▎▍▌▋▊▉"
ECG = "▁▁▁▂▃▅▇█▅▂▁▁▁▂▃▂▁▁▁▁"
OS_NAME = {b: a for a, b in OS_OPTIONS}


def bar(p, n=12, frame=None):
    """Clean segmented progress bar: ▰▰▰▰▱▱▱▱ (same width in every font, no ragged edge)."""
    p = float(p)
    p = 0.0 if p != p else min(max(p, 0.0), 100.0)
    full = int(round(p / 100 * n))
    if p > 0 and full == 0:
        full = 1
    return "▰" * full + "▱" * (n - full)


def spark(vals, hi=100.0, n=16):
    vals = list(vals)[-n:]
    hi = max(hi, max(vals, default=0), 1e-9)
    return "".join(SPARK[min(7, int(x / hi * 7.999))] for x in vals) or "▁"


def heartbeat(frame, width=20, alive=True):
    """Scrolling ECG line - the 'pulse' of a running VPS."""
    if not alive:
        return "▁" * width
    k = (frame * 3) % len(ECG)
    return (ECG * 3)[k:k + width]


def ms(x, dec=0):
    return "—" if x is None or x != x or x == float("inf") else f"{x:.{dec}f} ms"


def ws_ms():
    """Gateway latency in ms, or None while reconnecting (discord.py reports nan / inf then)."""
    l = bot.latency
    return l * 1000 if l == l and l != float("inf") else None


def dur(sec):
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    return f"{d}d {h}h {m}m {s}s" if d else f"{h}h {m}m {s}s" if h else f"{m}m {s}s"


def dur_short(sec):
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m {s}s"


def expired(v):
    return bool(v["expires"]) and datetime.fromisoformat(v["expires"]) < now() and not v["purge"]


def fmt_exp(v):
    if not v["expires"]:
        return "Never"
    delta = datetime.fromisoformat(v["expires"]) - now()
    if delta.total_seconds() < 0:
        return "Expired"
    return f"in {delta.days}d {delta.seconds // 3600}h" if delta.days else f"in {delta.seconds // 3600}h {delta.seconds % 3600 // 60}m"


def epoch(iso):
    return int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())


def exp_rel(v):
    """Discord relative timestamp - counts down live on the viewer's screen, no edits needed."""
    if not v["expires"]:
        return "`Never`"
    if datetime.fromisoformat(v["expires"]) < now():
        return "`Expired`"
    return f"<t:{epoch(v['expires'])}:R>"


def footer_text():
    return f"By JazzSpain • Cloud VPS • {PREFIX}help"        # fixed credit - not configurable


def brand(e):
    e.set_author(name=f"{BRAND}  •  VPS", icon_url=LOGO or None)
    e.set_footer(text=footer_text())
    e.timestamp = discord.utils.utcnow()
    return e


def card(kind, title, text="", chrome=True):
    color = {"ok": LIME, "err": RED, "warn": AMBER, "info": LIME}[kind]
    icon = {"ok": "✅", "err": "❌", "warn": "⚠️", "info": "◈"}[kind]
    e = Embed(title=f"{icon}  {title}" if title else None, description=text or None, color=color)
    return brand(e) if chrome else e


def good(title, text="", **k):
    return card("ok", title, text, **k)


def bad(title, text="", **k):
    return card("err", title, text, **k)


def caution(title, text="", **k):
    return card("warn", title, text, **k)


def note(title, text="", **k):
    return card("info", title, text, **k)


def with_gif(e, name, slot="thumbnail"):
    """Point an embed at assets/<name>.gif. Returns the kwargs to pass to send() (empty when there is no GIF)."""
    f = gif_file(name)
    if not f:
        return {}
    (e.set_thumbnail if slot == "thumbnail" else e.set_image)(url=f"attachment://{name}.gif")
    return {"file": f}


def edit_gif(e, name=None, slot="thumbnail"):
    """kwargs for message.edit(): swap the attached GIF (or drop it when name is None)."""
    f = gif_file(name) if name else None
    if not f:
        return {"attachments": []}
    (e.set_thumbnail if slot == "thumbnail" else e.set_image)(url=f"attachment://{name}.gif")
    return {"attachments": [f]}


# ───────────────────────────── host stats (real numbers) ─────────────────────────────
def host_uptime():
    try:
        return float(open("/proc/uptime").read().split()[0])
    except OSError:
        return None


def host_load():
    try:
        return os.getloadavg()
    except OSError:
        return None


_CPU_PREV = [None]


def host_cpu():
    """Whole-machine CPU % since the previous call (from /proc/stat)."""
    try:
        p = [int(x) for x in open("/proc/stat").readline().split()[1:9]]
        idle, tot = p[3] + p[4], sum(p)
        prev, _CPU_PREV[0] = _CPU_PREV[0], (idle, tot)
        if prev and tot > prev[1]:
            return max(0.0, min(100.0, (1 - (idle - prev[0]) / (tot - prev[1])) * 100))
    except (OSError, ValueError, IndexError):
        pass
    return None


def host_mem():
    """(used_gb, total_gb) - honours a container memory limit when there is one."""
    try:
        m = {}
        for line in open("/proc/meminfo"):
            k, _, rest = line.partition(":")
            m[k] = int(rest.split()[0]) * 1024
        tot, used = m["MemTotal"], m["MemTotal"] - m.get("MemAvailable", m.get("MemFree", 0))
        try:
            lim = open("/sys/fs/cgroup/memory.max").read().strip()
            if lim.isdigit() and int(lim) < tot:
                tot, used = int(lim), int(open("/sys/fs/cgroup/memory.current").read())
        except (OSError, ValueError):
            pass
        return used / 1073741824, tot / 1073741824
    except (OSError, KeyError, ValueError):
        return None


def host_disk():
    try:
        u = shutil.disk_usage(DISK_DIR)
        return u.used / 1073741824, u.total / 1073741824
    except OSError:
        return None


# ───────────────────────────── live VPS panel ─────────────────────────────
PANEL_GIF = {}      # message id -> name of the status GIF currently attached to that panel


async def build_panel(v, frame=None):
    """Returns (embed, state_gif_name)."""
    i = await info(v)
    st = i["state"]
    live = frame is not None
    f = frame or 0
    color = {"running": (LIME, LIME2)[f % 2], "missing": GRAY}.get(st, RED)
    e = Embed(color=color)
    e.title = f"{SPIN[f % len(SPIN)] if live else '◈'}  VPS #{vps_number(v)}  •  {v['id']}"
    badge = {"running": "🟢 **ONLINE**", "missing": "⚠️ **FILES MISSING**"}.get(st, "🔴 **OFFLINE**")
    if live:
        badge += f"　🔵 **LIVE** `{LIVE_INTERVAL}s`"
    up = "—"
    ram_t = v["ram"] * 1024
    if st == "running":
        try:
            t = datetime.strptime(i["started"][:19], "%Y-%m-%dT%H:%M:%S")
            up = dur((now() - t).total_seconds())
        except ValueError:
            pass
        cpu = min(100.0, i["cpu"] / max(v["cpu"], 1))
        h = HIST.setdefault(v["id"], deque(maxlen=16))
        h.append(cpu)
        rp = i["ram"] / ram_t * 100 if ram_t else 0
        du = i["disk"]
        dp = (du / v["disk"] * 100) if (du is not None and v["disk"]) else None
        lvl = "🟢 Normal" if cpu < 60 else "🟡 High" if cpu < 85 else "🔴 Critical"
        rows = [f"CPU  {bar(cpu, 12, frame)} {cpu:5.1f}%", f"RAM  {bar(rp, 12, frame)} {rp:5.1f}%"]
        if dp is not None:
            rows.append(f"DISK {bar(dp, 12, frame)} {dp:5.1f}%")
        rows += ["─" * 24, f"CPU▸ {spark(h)}", f"♥    {heartbeat(f)}"]
        e.description = badge + "\n```\n" + "\n".join(rows) + "\n```"
    else:
        lvl = "—"
        e.description = badge + "\n" + ("*Press* **▶ Start** *to boot this VPS.*" if st != "missing" else "*Press* **Reinstall** *to rebuild it.*")
    e.add_field(name="🐧 System", value=f"`{OS_NAME.get(v['image'], v['image'])}`", inline=True)
    e.add_field(name="🏷️ Hostname", value=f"`{hostname_of(v)}`", inline=True)
    e.add_field(name="🖧 Node", value=f"`{(get_node(v['node_id']) or {'name': '?'})['name']}`", inline=True)
    if st == "running":
        e.add_field(name="🧠 Memory", value=f"`{i['ram']:.0f} / {ram_t} MB`", inline=True)
        e.add_field(name="💽 Disk (soft)", value=f"`{i['disk']:.1f} / {v['disk']} GB`" if i["disk"] is not None else f"`— / {v['disk']} GB`", inline=True)
        e.add_field(name="⚙️ CPU", value=f"`{v['cpu']} core{'s' if v['cpu'] != 1 else ''}` • {lvl}", inline=True)
    else:
        e.add_field(name="🧠 Memory", value=f"`{v['ram']} GB` shared", inline=True)
        e.add_field(name="💽 Disk (soft)", value=f"`{v['disk']} GB`", inline=True)
        e.add_field(name="⚙️ CPU", value=f"`{v['cpu']} core{'s' if v['cpu'] != 1 else ''}` shared", inline=True)
    e.add_field(name="⏱️ Uptime", value=f"`{up}`", inline=True)
    e.add_field(name="📅 Expires", value=exp_rel(v), inline=True)
    e.add_field(name="🔒 Purge Guard", value="🔐 On" if v["purge"] else "🔓 Off", inline=True)
    if st == "running":
        e.add_field(name="📡 Latency", value=f"Bot `{ms(ws_ms())}` • Node `{ms(i['node_ms'])}` • VPS→Internet `{ms(i['ping'], 1)}`", inline=False)
    else:
        e.add_field(name="📡 Latency", value=f"Bot `{ms(ws_ms())}` • Node `{ms(i.get('node_ms'))}`", inline=False)
    e.set_author(name=f"{BRAND}  •  VPS PANEL", icon_url=LOGO or None)
    e.set_footer(text=footer_text())
    e.timestamp = discord.utils.utcnow()
    return e, {"running": "online", "missing": "missing"}.get(st, "offline")


async def push_panel(msg, v, frame=None, view=None):
    """Edit a panel message; swaps the animated status GIF (online / offline / missing) only when the state changed."""
    e, key = await build_panel(v, frame)
    kw = {} if view is None else {"view": view}
    have, f = PANEL_GIF.get(msg.id), None
    if gif_exists(key):
        if have != key:
            f = gif_file(key)
            kw["attachments"] = [f]
        e.set_thumbnail(url=f"attachment://{key}.gif")
    try:
        await msg.edit(embed=e, **kw)
        if f:
            PANEL_GIF[msg.id] = key
    except discord.NotFound:
        raise
    except discord.HTTPException:
        if not f:
            raise
        e.set_thumbnail(url=None)       # GIF swap was refused: still refresh the stats
        kw.pop("attachments", None)
        await msg.edit(embed=e, **kw)


async def send_panel(dest, v, view):
    e, key = await build_panel(v, 0)
    kw = {}
    if gif_exists(key):
        e.set_thumbnail(url=f"attachment://{key}.gif")
        kw["file"] = gif_file(key)
    m = await dest.send(embed=e, view=view, **kw)
    if kw:
        PANEL_GIF[m.id] = key
    return m


# ───────────────────────── fleet stats + live dashboard ─────────────────────────
FLEET = {"total": 0, "cap": 0, "running": 0, "expired": 0, "users": 0, "nodes": [], "cpu": None}
TICK = 0
H_RUN, H_CPU, H_WS = deque(maxlen=20), deque(maxlen=20), deque(maxlen=20)


async def _node_probe(nd):
    t0 = time.perf_counter()
    procs = await scan()
    ids = [r["id"] for r in q("SELECT id FROM vps WHERE node_id=?", nd["id"])]
    return {"name": nd["name"], "id": nd["id"], "max": nd["max_vps"], "ok": True,
            "ms": (time.perf_counter() - t0) * 1000, "running": sum(1 for i in ids if procs.get(f"vps-{i}")),
            "used": len(ids)}


async def refresh_fleet():
    nodes = await asyncio.gather(*[_node_probe(n) for n in q("SELECT * FROM nodes")])
    rows = q("SELECT owner, expires, purge FROM vps")
    FLEET.update(total=len(rows), cap=sum(n["max_vps"] for n in q("SELECT * FROM nodes")),
                 running=sum(n["running"] for n in nodes), expired=sum(1 for r in rows if expired(r)),
                 users=len({r["owner"] for r in rows}), nodes=list(nodes))


def poke():
    """Something changed (start/stop/create/delete): refresh the numbers + presence right now instead of waiting for the next tick."""
    async def _go():
        global PRES
        try:
            await refresh_fleet()
            PRES = -1                       # next presence = the instances / online / expired line
            await set_presence()
        except Exception:
            log.debug("poke failed", exc_info=True)
    try:
        asyncio.get_running_loop().create_task(_go())
    except RuntimeError:
        pass


def build_dashboard():
    f = TICK
    t, c, r, x = FLEET["total"], FLEET["cap"], FLEET["running"], FLEET["expired"]
    free = max(c - t, 0)
    e = Embed(title=f"{SPIN[f % len(SPIN)]}  {BRAND} • Live Dashboard", color=(LIME, LIME2)[f % 2])
    rows = [f"INSTANCES {bar(t / c * 100 if c else 0, 12, f)} {t}/{c}",
            f"ONLINE    {bar(r / t * 100 if t else 0, 12, f)} {r}",
            f"EXPIRED   {bar(x / t * 100 if t else 0, 12)} {x}"]
    hc, hm, hd = FLEET.get("cpu"), host_mem(), host_disk()
    if hc is not None:
        rows.append(f"HOST CPU  {bar(hc, 12, f)} {hc:.0f}%")
    if hm:
        rows.append(f"HOST RAM  {bar(hm[0] / hm[1] * 100, 12, f)} {hm[0]:.1f}/{hm[1]:.1f}G")
    if hd:
        rows.append(f"HOST DISK {bar(hd[0] / hd[1] * 100, 12)} {hd[0]:.0f}/{hd[1]:.0f}G")
    e.description = (f"🔴 **LIVE** • updates every second\n```\n" + "\n".join(rows) + "\n```")
    hu, ld = host_uptime(), host_load()
    e.add_field(name="🟢 Active", value=f"`{r}` running", inline=True)
    e.add_field(name="📦 Remaining", value=f"`{free}` free slots", inline=True)
    e.add_field(name="👥 Users", value=f"`{FLEET['users']}`", inline=True)
    e.add_field(name="⏱️ Bot uptime", value=f"`{dur(time.time() - START_TIME)}`\nsince <t:{int(START_TIME)}:R>", inline=True)
    e.add_field(name="🖧 Host uptime", value=f"`{dur(hu)}`" if hu else "`n/a`", inline=True)
    e.add_field(name="⚙️ Load 1/5/15", value=f"`{' / '.join(f'{x:.2f}' for x in ld)}`" if ld else "`n/a`", inline=True)
    e.add_field(name="📈 Trends", value=(f"`{spark(H_RUN, max(max(H_RUN, default=1), 1))}` online VPS\n"
                                          f"`{spark(H_CPU)}` host CPU\n`{spark(H_WS, 300)}` ping • now `{ms(ws_ms())}`"), inline=False)
    e.add_field(name="🖧 Nodes", value="\n".join(
        f"{'🟢' if n['ok'] else '🔴'} **{n['name']}** • `{ms(n['ms'])}` • `{bar(n['used'] / n['max'] * 100 if n['max'] else 0, 8)}` {n['used']}/{n['max']} • {n['running']} up"
        for n in FLEET["nodes"]) or "—", inline=False)
    if gif_exists("banner"):
        e.set_image(url="attachment://banner.gif")
    return brand(e)


# ───────────────────────────── presence (what the bot "Watches") ─────────────────────────────
PRES = -1                      # first presence shown = index 0 (instances | online | expired)
_PRES_AT = [0.0]


def presence_texts():
    t, c, r, x = FLEET["total"], FLEET["cap"], FLEET["running"], FLEET["expired"]
    hu, hc, hm = host_uptime(), FLEET.get("cpu"), host_mem()
    texts = [f"{t}/{c} instances | ● {r} online | ○ {x} expired",
             f"{max(c - t, 0)} VPS remaining | ● {r} active"]
    texts.append(f"⏱ bot up {dur_short(time.time() - START_TIME)}" + (f" | host up {dur_short(hu)}" if hu else ""))
    live = [f"📡 {ws_ms():.0f}ms"] if ws_ms() is not None else []
    if hc is not None:
        live.append(f"CPU {hc:.0f}%")
    if hm:
        live.append(f"RAM {hm[0] / hm[1] * 100:.0f}%")
    texts.append(" | ".join(live))
    texts.append(f"{PREFIX}help | {BRAND}")
    return texts


async def set_presence():
    global PRES
    if not bot.is_ready() or time.time() - _PRES_AT[0] < 4:      # stay far below Discord's presence rate limit
        return
    _PRES_AT[0] = time.time()
    PRES += 1
    texts = [presence_texts()[0], f"{PREFIX}help"]            # 1) instances | online | expired   2) <prefix>help
    await bot.change_presence(status=discord.Status.online,
                              activity=discord.Activity(type=discord.ActivityType.watching, name=texts[PRES % len(texts)][:120]))


# ───────────────────────────── UI helpers ─────────────────────────────
class Picker(discord.ui.View):
    """One-shot dropdown. `await pv.wait_value()` returns the chosen value or None."""
    def __init__(self, user_id, placeholder, options):
        super().__init__(timeout=120)
        self.user_id, self.value, self.ev = user_id, None, asyncio.Event()
        self.sel = discord.ui.Select(placeholder=placeholder, options=options[:25])
        self.sel.callback = self.cb
        self.add_item(self.sel)
        animate_view(self)

    async def interaction_check(self, i):
        if i.user.id == self.user_id:
            return True
        await i.response.send_message(embed=bad("Not your menu", "This menu belongs to someone else.", chrome=False), ephemeral=True)
        return False

    async def cb(self, i):
        self.value = self.sel.values[0]
        label = next(o.label for o in self.sel.options if o.value == self.value)
        await i.response.edit_message(content=None, embed=good("Selected", f"**{label}**", chrome=False), view=None)
        self.ev.set()
        self.stop()

    async def wait_value(self):
        try:
            await asyncio.wait_for(self.ev.wait(), 120)
        except asyncio.TimeoutError:
            return None
        return self.value


OS_DESC = {"ubuntu:22.04": "Stable and widely supported • Jammy Jellyfish", "ubuntu:24.04": "Newest packages • Noble Numbat"}
OS_TAG = {"ubuntu:22.04": "Recommended for most apps", "ubuntu:24.04": "Latest release"}


def os_options():
    return [discord.SelectOption(label=f"{a} LTS", value=b, emoji="🐧", description=OS_DESC.get(b)) for a, b in OS_OPTIONS]


def confirm_options(yes):
    return [discord.SelectOption(label=yes, value="yes", emoji="⚠️", description="This cannot be undone"),
            discord.SelectOption(label="Cancel", value="no", emoji="❌", description="Keep everything as it is")]


def setup_card(title, text, spec):
    """One clean 'new VPS' card: the plan on top, the current question below."""
    owner, ram, cpu, disk, days = spec
    e = Embed(title=title, description=text, color=LIME)
    e.add_field(name="Owner", value=owner.mention, inline=True)
    e.add_field(name="Plan", value=f"`{ram} GB` RAM\n`{cpu}` vCPU\n`{disk} GB` SSD", inline=True)
    e.add_field(name="Duration", value=f"`{days} days`" if days else "`No expiry`", inline=True)
    e.set_footer(text="New VPS setup  |  By JazzSpain")
    return e


async def pick_node(ctx, spec=None):
    opts = []
    for n in q("SELECT * FROM nodes"):
        used = q("SELECT COUNT(*) c FROM vps WHERE node_id=?", n["id"])[0]["c"]
        if used < n["max_vps"]:
            opts.append(discord.SelectOption(label=f"{n['name']} • {used}/{n['max_vps']} used", value=str(n["id"]), emoji="📡",
                                             description=f"{n['max_vps'] - used} slots free"))
    if not opts:
        await ctx.send(embed=bad("No capacity", "All nodes are full. Raise the limit with the slot command or free a slot."))
        return None
    if len(opts) == 1:
        return int(opts[0].value)
    pv = Picker(ctx.author.id, "Choose a node", opts)
    m = await ctx.send(embed=setup_card("Where should it run?", "Select the node that will host this VPS.", spec) if spec
                       else note("Choose a node", "Where should this VPS run?", chrome=False), view=pv)
    val = await pv.wait_value()
    try:
        await m.delete()
    except discord.HTTPException:
        pass
    return int(val) if val else None


async def pick_os(ctx, spec=None):
    pv = Picker(ctx.author.id, "Choose a system", os_options())
    m = await ctx.send(embed=setup_card("Pick a system image", "Choose the Ubuntu release this VPS will boot with.\nIt installs in a few minutes after you choose.", spec) if spec
                       else note("Choose a system", "Pick the Ubuntu release for this VPS.", chrome=False), view=pv)
    val = await pv.wait_value()
    try:
        await m.delete()
    except discord.HTTPException:
        pass
    return val


def user_limit(uid):
    r = q("SELECT max_vps FROM user_limits WHERE user_id=?", uid)
    return r[0]["max_vps"] if r else int(get_set("default_limit", str(DEFAULT_LIMIT)))


def user_count(uid):
    return q("SELECT COUNT(*) c FROM vps WHERE owner=?", uid)[0]["c"]


class Progress:
    """Animated 'working' card: spinner + step bar + elapsed timer that keeps ticking while a long job runs."""
    def __init__(self, title, steps):
        self.title, self.steps, self.step, self.text = title, steps, 0, "Starting…"
        self.t0, self.frame, self.msg, self.task, self.gif = time.time(), 0, None, None, False

    def embed(self):
        e = Embed(title=f"{SPIN[self.frame % len(SPIN)]}  {self.title}", color=(LIME, LIME2)[self.frame % 2])
        pct = (self.step - 0.5) / self.steps * 100 if self.step else 0
        el = int(time.time() - self.t0)
        e.description = (f"**{self.text}**\n```\n{bar(pct, 20, self.frame)}  step {self.step}/{self.steps}\n```"
                         f"⏱️ Elapsed `{el // 60:02d}:{el % 60:02d}`")
        if self.gif:
            e.set_thumbnail(url="attachment://loading.gif")
        return brand(e)

    async def start(self, send):
        self.gif = gif_exists("loading")
        e = self.embed()
        self.msg = await send(embed=e, **({"file": gif_file("loading")} if self.gif else {}))
        self.task = asyncio.create_task(self._loop())
        return self.msg

    async def _loop(self):
        try:
            nxt = time.time()
            while True:
                nxt += 1
                await asyncio.sleep(max(0.0, nxt - time.time()))      # fixed 1s grid -> the timer never skips
                if nxt < time.time() - 1:
                    nxt = time.time()
                self.frame += 1
                await self._draw()
        except asyncio.CancelledError:
            pass

    async def _draw(self):
        try:
            await self.msg.edit(embed=self.embed())
        except discord.HTTPException:
            pass

    async def __call__(self, text):
        self.step, self.text = min(self.step + 1, self.steps), text
        await self._draw()

    async def finish(self, embed, gif=None, content=None):
        if self.task:
            self.task.cancel()
        kw = edit_gif(embed, gif)
        if content is not None:
            kw["content"] = content
        await self.msg.edit(embed=embed, **kw)


async def apply_edit(v, ram, cpu, disk, add_days=0):
    """Admin edit. Returns a list of human-readable notes."""
    notes = []
    if disk < v["disk"]:
        notes.append(f"⚠️ Disk shrink is not supported (protects user data) – kept **{v['disk']} GB**.")
        disk = v["disk"]
    elif disk > v["disk"]:
        notes.append(f"💽 Disk quota raised to **{disk} GB** (soft quota).")
    ex("UPDATE vps SET ram=?, cpu=?, disk=? WHERE id=?", ram, cpu, disk, v["id"])
    if ram != v["ram"] or cpu != v["cpu"]:
        notes.append("🧠 RAM/CPU updated (shared mode – shown on the panel).")
    if add_days:
        base = max(now(), datetime.fromisoformat(v["expires"])) if v["expires"] else now()
        ex("UPDATE vps SET expires=? WHERE id=?", (base + timedelta(days=add_days)).isoformat(), v["id"])
        notes.append(f"📅 Extended by **{add_days} days**.")
    INFO_CACHE.pop(v["id"], None)
    return notes


async def deploy_flow(ctx, owner, ram, cpu, disk, free=False, days=None, dedi=False):
    if not is_admin(owner):
        lim, cnt = user_limit(owner.id), user_count(owner.id)
        if cnt >= lim:
            return await ctx.send(embed=bad("VPS limit reached", f"{owner.mention} has **{cnt}/{lim}** VPS.\n"
                                            f"Admins can raise it with `{PREFIX}userlimit @user <n>`."))
    spec = (owner, ram, cpu, disk, EXPIRY_DAYS if days is None else days)
    node_id = await pick_node(ctx, spec)
    if not node_id:
        return
    image = await pick_os(ctx, spec)
    if not image:
        return
    vid = uuid.uuid4().hex[:8]
    days = EXPIRY_DAYS if days is None else days
    exp = (now() + timedelta(days=days)).isoformat() if days else None
    ex("INSERT INTO vps(id,owner,node_id,image,ram,cpu,disk,created,expires,free,hostname) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
       vid, owner.id, node_id, image, ram, cpu, disk, now().isoformat(), exp, 1 if free else 0,
       make_hostname(owner.name, vid))
    if dedi:
        ex("UPDATE vps SET dedi=1 WHERE id=?", vid)
    v = get_vps(vid)
    prog = Progress("Creating your VPS", 3)
    await prog.start(ctx.send)
    try:
        issues = await provision(v, prog)
    except Exception as e:
        log.exception("provision failed")
        await destroy(get_vps(vid) or v)
        ex("DELETE FROM vps WHERE id=?", vid)
        poke()
        return await prog.finish(bad("Creation failed", f"```{str(e)[:900]}```"))
    poke()
    v = get_vps(vid)
    # ---- full details + control panel go to the OWNER'S DM ----
    det = Embed(title="🌟  Your VPS is ready", color=LIME)
    det.add_field(name="👤 Owner", value=owner.mention, inline=True)
    det.add_field(name="🆔 VPS", value=f"#{vps_number(v)} • `{vid}`", inline=True)
    det.add_field(name="🏷️ Hostname", value=f"`{hostname_of(v)}`", inline=True)
    det.add_field(name="🖧 Node", value=f"`{get_node(v['node_id'])['name']}`", inline=True)
    det.add_field(name="🐧 OS", value=f"`{OS_NAME.get(image, image)}`", inline=True)
    det.add_field(name="📅 Expires", value=exp_rel(v), inline=True)
    kind_ram, kind_cpu = ("plan view", f"pinned to {len(dedi_cores(v))}") if is_dedi(v) else ("shared", "shared")
    det.add_field(name="📦 Resources", value=f"```\nRAM   {ram} GB  ({kind_ram})\nCPU   {cpu} core{'s' if cpu != 1 else ''}  ({kind_cpu})\nDISK  {disk} GB  ({v['mode']})\n```", inline=False)
    det.add_field(name="🎛️ Control", value=f"Use the buttons below, or `{PREFIX}manage` in any channel the bot can see (or right here in DMs).\n"
                                         f"Press **SSHX** or **Console** to get your terminal – the link is always sent privately here.", inline=False)
    if issues:
        det.add_field(name="⚠️ Note", value=issues[:500], inline=False)
    brand(det)
    sent = False
    try:
        await owner.send(embed=det, **with_gif(det, "success"))
        panel = Panel(vid, owner.id, admin_view=is_admin(owner), persistent=True)
        pm = await send_panel(owner, v, panel)
        ex("UPDATE vps SET dm_msg=? WHERE id=?", pm.id, vid)
        panel.start_live(pm)
        sent = True
    except discord.Forbidden:
        sent = False
    if sent:
        await prog.finish(good("VPS Created", f"{owner.mention} your VPS `{vid}` is ready!\n📩 Details and your live control panel were sent to your **DMs**."),
                          gif="success", content=owner.mention)
    else:
        await prog.finish(caution("VPS Created", f"{owner.mention} your VPS `{vid}` is ready, but I couldn't DM you.\n"
                                  f"Enable **Direct Messages** from server members, then use `{PREFIX}manage` to open your panel."),
                          gif="success", content=owner.mention)


# ───────────────────────────── manage panel ─────────────────────────────
locks = {}


class EditModal(discord.ui.Modal):
    def __init__(self, v):
        super().__init__(title=f"Edit VPS {v['id']}")
        self.vid = v["id"]
        self.ram = discord.ui.TextInput(label="RAM (GB)", default=str(v["ram"]), max_length=5)
        self.cpu = discord.ui.TextInput(label="CPU cores", default=str(v["cpu"]), max_length=3)
        self.disk = discord.ui.TextInput(label="Dedicated disk (GB, grow only)", default=str(v["disk"]), max_length=6)
        self.days = discord.ui.TextInput(label="Extend expiry by days (0 = none)", default="0", max_length=4)
        for c in (self.ram, self.cpu, self.disk, self.days):
            self.add_item(c)

    async def on_submit(self, i):
        if not is_admin(i.user):
            return await i.response.send_message(embed=bad("Admins only", chrome=False), ephemeral=True)
        try:
            ram, cpu, disk, days = (int(x.value) for x in (self.ram, self.cpu, self.disk, self.days))
            assert min(ram, cpu, disk) >= 1 and days >= 0
        except (ValueError, AssertionError):
            return await i.response.send_message(embed=caution("Check your numbers", "Use whole numbers (RAM / CPU / disk ≥ 1).", chrome=False), ephemeral=True)
        v = get_vps(self.vid)
        if not v:
            return await i.response.send_message(embed=bad("VPS no longer exists", chrome=False), ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        notes = await apply_edit(v, ram, cpu, disk, days)
        await i.followup.send(embed=good("VPS updated", "\n".join(notes) or "Saved."), ephemeral=True)


class Panel(discord.ui.View):
    def __init__(self, vid, owner_id, admin_view=False, persistent=False):
        # persistent = DM panel: never times out, survives bot restarts
        super().__init__(timeout=None if persistent else 900)
        self.vid, self.owner_id, self.message, self.live, self.frame = vid, owner_id, None, None, 0
        self.persistent = persistent
        if not admin_view:
            self.remove_item(self.b_renew)
            self.remove_item(self.b_edit)
        animate_view(self)

    def start_live(self, message):
        self.message = message
        if self.live and not self.live.done():
            return
        self.live = asyncio.create_task(self._live())

    async def _live(self):
        deadline = time.time() + 900          # live refresh for 15 min, then press Refresh to resume
        try:
            nxt = time.time()
            while not self.is_finished() and time.time() < deadline:
                nxt += LIVE_INTERVAL
                await asyncio.sleep(max(0.0, nxt - time.time()))      # fixed beat: no drift, no skipped seconds
                if nxt < time.time() - LIVE_INTERVAL:
                    nxt = time.time()
                v = get_vps(self.vid)
                if not v:
                    return
                lk = locks.get(v["id"])
                if lk and lk.locked():
                    continue
                self.frame += 1
                try:
                    await push_panel(self.message, v, self.frame)
                except discord.NotFound:
                    return
                except Exception:
                    log.debug("live edit failed", exc_info=True)
        except asyncio.CancelledError:
            pass

    async def on_timeout(self):
        if self.live:
            self.live.cancel()
        for c in self.children:
            c.disabled = True
        try:
            await self.message.edit(view=self)
        except Exception:
            pass

    async def interaction_check(self, i):
        # ONLY the owner of the VPS can press anything on this panel
        if i.user.id == self.owner_id:
            return True
        await i.response.send_message(embed=bad("This isn't your VPS", "Only the owner can control it.", chrome=False), ephemeral=True)
        return False

    async def redraw(self, i):
        v = get_vps(self.vid)
        if v:
            await push_panel(i.message, v, self.frame, view=self)

    async def act(self, i, action):
        v = get_vps(self.vid)
        if not v:
            return await i.response.send_message(embed=bad("This VPS no longer exists", chrome=False), ephemeral=True)
        lock = locks.setdefault(v["id"], asyncio.Lock())
        if lock.locked():
            return await i.response.send_message(embed=caution("Busy", "Another action is already running on this VPS.", chrome=False), ephemeral=True)
        async with lock:
            try:
                await self._do(i, v, action)
            except Exception as e:
                log.exception("panel action failed")
                try:
                    await i.followup.send(embed=bad(f"{action.title()} failed", f"```{str(e)[:300]}```", chrome=False), ephemeral=True)
                except discord.HTTPException:
                    pass

    async def _do(self, i, v, action):
        if action in ("start", "stop", "restart", "refresh"):
            await i.response.defer()
            if action in ("start", "restart") and expired(v):
                return await i.followup.send(embed=bad("VPS expired", "Ask an admin to renew it.", chrome=False), ephemeral=True)
            if action != "refresh":
                ok, err = await lifecycle(v, action)
                if not ok:
                    await i.followup.send(embed=bad(f"Could not {action}", f"```{err[:400]}```", chrome=False), ephemeral=True)
            elif self.persistent and i.message:
                self.start_live(i.message)       # resume live updates after pressing Refresh
            await self.redraw(i)
        elif action == "sshx":
            await i.response.defer(ephemeral=True, thinking=True)
            if (await info(v))["state"] != "running":
                return await i.followup.send(embed=caution("VPS is offline", "Press **Start** first.", chrome=False), ephemeral=True)
            link = await sshx_link(v)
            try:   # the link is private: it goes to the owner's DM, never the channel
                await i.user.send(embed=note(f"SSHX Session • VPS {v['id']}", f"{link}\n\nPress **SSHX** again for a brand-new session."))
            except discord.Forbidden:
                return await i.followup.send(embed=bad("I can't DM you", "Enable **Direct Messages** from server members and press **SSHX** again.", chrome=False), ephemeral=True)
            await i.followup.send(embed=good("Link sent", "Your SSHX link is in your **DMs**.", chrome=False), ephemeral=True)
        elif action == "console":
            await i.response.defer(ephemeral=True, thinking=True)
            if (await info(v))["state"] != "running":
                return await i.followup.send(embed=caution("VPS is offline", "Press **Start** first.", chrome=False), ephemeral=True)
            c = await console_link(v)
            try:   # credentials are private: DM only
                await i.user.send(embed=note(f"Web Console • VPS {v['id']}",
                                             f"**Open:** {c['url']}\n**Username:** `{c['user']}`\n**Password:** `{c['pw']}`\n\n"
                                             f"Via {c['via']}. The link stops working when you press **Console** again or stop the VPS."))
            except discord.Forbidden:
                await close_console(v)
                return await i.followup.send(embed=bad("I can't DM you", "Enable **Direct Messages** from server members and press **Console** again.", chrome=False), ephemeral=True)
            await i.followup.send(embed=good("Console ready", "Your link and login are in your **DMs**.", chrome=False), ephemeral=True)
        elif action == "reinstall":
            pv = Picker(i.user.id, "Select new OS", os_options())
            await i.response.send_message(embed=note("Reinstall", "Choose the new OS – **all data will be wiped**.", chrome=False), view=pv, ephemeral=True)
            image = await pv.wait_value()
            if not image:
                return
            cv = Picker(i.user.id, "Confirm", confirm_options("Yes, wipe & reinstall"))
            await i.followup.send(embed=caution("Erase everything?", "This wipes the whole VPS and installs a fresh system.", chrome=False), view=cv, ephemeral=True)
            if await cv.wait_value() != "yes":
                return
            ex("UPDATE vps SET image=? WHERE id=?", image, v["id"])
            v = get_vps(v["id"])
            prog = Progress("Reinstalling", 4)
            await prog.start(lambda **kw: i.followup.send(ephemeral=True, wait=True, **kw))
            try:
                issues = await provision(v, prog, fresh=False)
                await prog.finish(good("Reinstall complete", ("⚠️ " + issues) if issues else "Fresh system is up and running."), gif="success")
            except Exception as e:
                await prog.finish(bad("Reinstall failed", f"```{str(e)[:400]}```"))
            poke()
            await self.redraw(i)
        elif action == "delete":
            cv = Picker(i.user.id, "Confirm", confirm_options("Yes, delete this VPS"))
            await i.response.send_message(embed=caution("Delete this VPS?", "It will be removed **permanently** with all its data.", chrome=False), view=cv, ephemeral=True)
            if await cv.wait_value() != "yes":
                return
            await destroy(v)
            ex("DELETE FROM vps WHERE id=?", v["id"])
            poke()
            PANEL_GIF.pop(i.message.id, None)
            await i.message.edit(embed=good("VPS deleted", f"`{v['id']}` was removed."), attachments=[], view=None)
            if self.live:
                self.live.cancel()
            self.stop()

    @discord.ui.button(custom_id="vp_start", label="Start", emoji="▶️", style=discord.ButtonStyle.success, row=0)
    async def b_start(self, i, b):
        await self.act(i, "start")

    @discord.ui.button(custom_id="vp_stop", label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def b_stop(self, i, b):
        await self.act(i, "stop")

    @discord.ui.button(custom_id="vp_restart", label="Restart", emoji="🔁", style=discord.ButtonStyle.primary, row=0)
    async def b_restart(self, i, b):
        await self.act(i, "restart")

    @discord.ui.button(custom_id="vp_refresh", label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def b_refresh(self, i, b):
        await self.act(i, "refresh")

    @discord.ui.button(custom_id="vp_console", label="Console", emoji="🖥️", style=discord.ButtonStyle.secondary, row=1)
    async def b_console(self, i, b):
        await self.act(i, "console")

    @discord.ui.button(custom_id="vp_sshx", label="SSHX", emoji="🔗", style=discord.ButtonStyle.secondary, row=1)
    async def b_sshx(self, i, b):
        await self.act(i, "sshx")

    @discord.ui.button(custom_id="vp_reinstall", label="Reinstall", emoji="💿", style=discord.ButtonStyle.secondary, row=1)
    async def b_reinstall(self, i, b):
        await self.act(i, "reinstall")

    @discord.ui.button(custom_id="vp_delete", label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=1)
    async def b_delete(self, i, b):
        await self.act(i, "delete")

    @discord.ui.button(custom_id="vp_renew", label="Renew +30d", emoji="📅", style=discord.ButtonStyle.success, row=2)
    async def b_renew(self, i, b):
        if not is_admin(i.user):
            return await i.response.send_message(embed=bad("Admins only", chrome=False), ephemeral=True)
        v = get_vps(self.vid)
        if not v:
            return await i.response.send_message(embed=bad("VPS no longer exists", chrome=False), ephemeral=True)
        await apply_edit(v, v["ram"], v["cpu"], v["disk"], 30)
        await i.response.send_message(embed=good("Renewed for 30 days", "Press **Start** if it was stopped.", chrome=False), ephemeral=True)

    @discord.ui.button(custom_id="vp_edit", label="Edit (Admin)", emoji="✏️", style=discord.ButtonStyle.primary, row=2)
    async def b_edit(self, i, b):
        if not is_admin(i.user):
            return await i.response.send_message(embed=bad("Admins only", chrome=False), ephemeral=True)
        v = get_vps(self.vid)
        if not v:
            return await i.response.send_message(embed=bad("VPS no longer exists", chrome=False), ephemeral=True)
        await i.response.send_modal(EditModal(v))


# ───────────────────────────── bot + commands ─────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)


VIEWS_LOADED = False


@bot.event
async def on_ready():
    try:
        rc, o, e = await run(PROOT, "--version", timeout=15)
    except FileNotFoundError:
        rc, o, e = 1, "", "proot not found - run: apt install proot"
    log.info("Logged in as %s | proot: %s", bot.user, o.splitlines()[0] if rc == 0 and o else f"ERROR {e}")
    # server renamed? rewrite every VPS hostname to  <servername>-<user>-<id>  (the bot re-applies it inside each VPS below)
    for r in q("SELECT id, hostname FROM vps WHERE hostname IS NOT NULL AND hostname<>''"):
        parts = r["hostname"].rsplit("-", 2)
        if len(parts) == 3 and parts[0] != HOST_SLUG:
            ex("UPDATE vps SET hostname=? WHERE id=?", f"{HOST_SLUG}-{parts[1]}-{parts[2]}", r["id"])
    for r in q("SELECT id, owner FROM vps WHERE hostname IS NULL OR hostname=''"):
        try:
            u = bot.get_user(r["owner"]) or await bot.fetch_user(r["owner"])
            nm = u.name
        except Exception:
            nm = None
        ex("UPDATE vps SET hostname=? WHERE id=?", make_hostname(nm, r["id"]), r["id"])
    for r in q("SELECT * FROM vps"):
        try:
            await asyncio.to_thread(_prepare_sync, r)
        except Exception:
            log.exception("prepare %s failed", r["id"])
    for r in q("SELECT * FROM vps WHERE up=1"):          # bring VPS back after a host/container restart
        if not expired(r) and os.path.isdir(rootfs(r)):
            try:
                await start_vps(r)
            except Exception as ex_:
                log.warning("auto-start %s failed: %s", r["id"], ex_)
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty - nobody can use admin commands!")
    if not ICONS:
        try:
            await load_icons()                  # animated emoji icons (first start only: builds + uploads them, ~30s)
        except Exception:
            log.exception("animated icons failed - continuing with normal emoji")
    global VIEWS_LOADED
    if not VIEWS_LOADED:   # re-attach DM control panels so their buttons keep working after a restart
        VIEWS_LOADED = True
        for r in q("SELECT id, owner, dm_msg FROM vps WHERE dm_msg IS NOT NULL"):
            bot.add_view(Panel(r["id"], r["owner"], admin_view=is_admin_id(r["owner"]), persistent=True), message_id=r["dm_msg"])
    await refresh_fleet()
    for t in (expiry_task, fleet_task, presence_task, dash_task, uptime_task, dedi_task):
        if not t.is_running():
            t.start()


@bot.event
async def on_command_error(ctx, err):
    err = getattr(err, "original", err)
    if isinstance(err, commands.CommandNotFound):
        return
    if isinstance(err, commands.CheckFailure):
        return await ctx.send(embed=bad("Admins only", "You need admin permission to use this command."))
    if isinstance(err, (commands.MissingRequiredArgument, commands.BadArgument)):
        return await ctx.send(embed=caution("Wrong usage", f"`{PREFIX}{ctx.command.qualified_name} {ctx.command.signature}`"))
    log.exception("command error", exc_info=err)
    await ctx.send(embed=bad("Something went wrong", f"```{str(err)[:300]}```"))


def _uptime_all_sync():
    for r in q("SELECT * FROM vps WHERE up=1"):
        if os.path.isdir(vdir(r)):
            _write_uptime(r)


@tasks.loop(seconds=3)
async def uptime_task():
    """Refresh every running VPS's private /proc/uptime (what `uptime`, neofetch, top ... show inside the VPS)."""
    await asyncio.to_thread(_uptime_all_sync)


@tasks.loop(seconds=3)
async def fleet_task():
    global TICK
    TICK += 1
    try:
        await refresh_fleet()
        FLEET["cpu"] = host_cpu()
        H_RUN.append(FLEET["running"])
        if ws_ms() is not None:
            H_WS.append(ws_ms())
        if FLEET["cpu"] is not None:
            H_CPU.append(FLEET["cpu"])
    except Exception:
        log.exception("fleet refresh failed")


@tasks.loop(seconds=15)
async def presence_task():
    try:
        await set_presence()
    except Exception:
        log.debug("presence update failed", exc_info=True)


@tasks.loop(seconds=1)
async def dash_task():
    items = [x for x in get_set("dashboards", "").split(",") if ":" in x]
    keep = []
    for it in items:
        cid, mid = it.split(":")
        try:
            ch = bot.get_channel(int(cid)) or await bot.fetch_channel(int(cid))
            await (await ch.fetch_message(int(mid))).edit(embed=build_dashboard())
            keep.append(it)
        except (discord.NotFound, discord.Forbidden):
            pass
        except Exception:
            keep.append(it)
    if len(keep) != len(items):
        put_set("dashboards", ",".join(keep))


@tasks.loop(minutes=10)
async def expiry_task():
    for v in q("SELECT * FROM vps WHERE expires IS NOT NULL AND expires < ? AND purge=0", now().isoformat()):
        await stop_vps(v)


# ───────────────────────────── help menu ─────────────────────────────
def help_embed(key):
    p = PREFIX
    e = Embed(color=LIME)
    if key == "users":
        e.title = "👤  User commands"
        e.description = (f"`{p}manage` – your own **live** panel (works in servers and DMs)\n"
                         f"`{p}list` – your VPS and their status\n"
                         f"`{p}deploy` – claim a free VPS *(when enabled)*\n"
                         f"`{p}ping` – bot, node and internet latency\n"
                         f"`{p}uptime` – bot / host uptime and live server stats\n\n"
                         f"🔒 SSHX links and console logins are always sent to your **DMs**.")
    elif key == "admins":
        e.title = "🛠️  Admin commands"
        e.description = (f"`{p}create <ram> <cpu> <storage> @user [days]` – create a VPS of any size\n"
                         f"`{p}create-dedi <ram> <cpu> <storage> @user [days]` – VPS that shows only its own plan\n"
                         f"`{p}editvps <vps_id> <ram> <cpu> <disk>` – edit a VPS (disk grows live)\n"
                         f"`{p}renew <vps_id> <days>` • `{p}delete-vps @user <vps_id>`\n"
                         f"`{p}purge-protect <vps_id> on|off`\n"
                         f"`{p}userlimit @user [n|reset]` • `{p}defaultlimit [n]`\n"
                         f"`{p}slotlimit set|add|remove <n>` – total VPS slots (e.g. `{p}slotlimit set 50`)\n"
                         f"`{p}freedeploy enable|disable|spec <ram> <cpu> <disk>|limit <n>`\n"
                         f"`{p}admin-add @user` • `{p}admin-remove @user` • `{p}admin-list`")
    elif key == "nodes":
        e.title = "🖧  Nodes & dashboard"
        e.description = (f"`{p}dashboard` – post a live fleet dashboard in this channel\n"
                         f"`{p}dashboard stop` – stop dashboards in this channel\n"
                         f"`{p}node-add <name> local [max]` • `{p}node-list` • `{p}node-remove <id>`\n"
                         f"`{p}slotlimit set <n>` • `{p}slotlimit add <n>` • `{p}slotlimit remove <n>` – change total VPS slots\n"
                         f"`{p}node-limit <id> <max>` – change a node's VPS capacity")
    else:
        t, c, r = FLEET["total"], FLEET["cap"], FLEET["running"]
        e.title = f"◈  {BRAND} VPS Bot"
        e.description = (f"Fast, private Ubuntu VPS you control from Discord.\n"
                         f"```\nINSTANCES {bar(t / c * 100 if c else 0, 12)} {t}/{c}\nONLINE    {bar(r / t * 100 if t else 0, 12)} {r}\n```"
                         f"Pick a category in the menu below. 👇")
        e.add_field(name="👤 Users", value=f"`{p}manage` `{p}list` `{p}deploy` `{p}ping` `{p}uptime`", inline=False)
        e.add_field(name="🛠️ Admins", value=f"`{p}create` `{p}editvps` `{p}renew` `{p}userlimit` `{p}slotlimit` `{p}freedeploy` …", inline=False)
        e.add_field(name="🖧 Nodes", value=f"`{p}dashboard` `{p}node-list` `{p}node-limit` …", inline=False)
    if gif_exists("banner"):
        e.set_image(url="attachment://banner.gif")
    return brand(e)


class HelpView(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=180)
        self.user_id, self.message = user_id, None
        self.sel = discord.ui.Select(placeholder="Choose a category…", options=[
            discord.SelectOption(label="Overview", value="home", emoji="🏠", description="Start here"),
            discord.SelectOption(label="User commands", value="users", emoji="👤", description="Manage your VPS"),
            discord.SelectOption(label="Admin commands", value="admins", emoji="🛠️", description="Create, edit, renew, limits"),
            discord.SelectOption(label="Nodes & dashboard", value="nodes", emoji="📡", description="Capacity and live dashboard")])
        self.sel.callback = self.cb
        self.add_item(self.sel)
        animate_view(self)

    async def interaction_check(self, i):
        if i.user.id == self.user_id:
            return True
        await i.response.send_message(embed=bad("Not your menu", f"Run `{PREFIX}help` to open your own.", chrome=False), ephemeral=True)
        return False

    async def cb(self, i):
        await i.response.edit_message(embed=help_embed(self.sel.values[0]), view=self)

    async def on_timeout(self):
        for c in self.children:
            c.disabled = True
        try:
            await self.message.edit(view=self)
        except Exception:
            pass


def loading_embed(title, text):
    e = Embed(title=f"⏳  {title}", description=text, color=LIME)
    if gif_exists("loading"):
        e.set_thumbnail(url="attachment://loading.gif")
    return brand(e)


async def loading_send(ctx, title="Checking…", text="Fetching live data, one moment."):
    """Every lookup command starts with this animated 'loading' card, then edits it into the result."""
    return await ctx.send(embed=loading_embed(title, text), **({"file": gif_file("loading")} if gif_exists("loading") else {}))


async def loading_done(msg, embed, gif=None, banner=False, min_wait=0.0, t0=None):
    """Replace the loading card with the result. `gif` = thumbnail GIF name, `banner` = attach the banner image."""
    if t0 is not None:
        await asyncio.sleep(max(0.0, min_wait - (time.time() - t0)))      # let the loading GIF be seen
    files = []
    if gif and gif_exists(gif):
        embed.set_thumbnail(url=f"attachment://{gif}.gif")
        files.append(gif_file(gif))
    if banner and gif_exists("banner"):
        embed.set_image(url="attachment://banner.gif")
        files.append(gif_file("banner"))
    try:
        await msg.edit(embed=embed, attachments=files)
    except discord.HTTPException:
        log.warning("GIF swap refused, editing without it", exc_info=True)
        embed.set_thumbnail(url=None)
        embed.set_image(url=None)
        await msg.edit(embed=embed, attachments=[])


@bot.command(name="help")
async def help_cmd(ctx):
    e = help_embed("home")
    view = HelpView(ctx.author.id)
    view.message = await ctx.send(embed=e, view=view, **({"file": gif_file("banner")} if gif_exists("banner") else {}))


def _lat(ms_):
    if ms_ is None:
        return "⚪", "No response"
    return ("🟢", "Excellent") if ms_ < 100 else ("🟡", "Good") if ms_ < 200 else ("🟠", "Fair") if ms_ < 350 else ("🔴", "Slow")


@bot.command(name="ping")
async def ping(ctx):
    t0 = time.time()
    m = await loading_send(ctx, "Measuring latency…", "Testing the gateway, Discord API and internet route.")
    t = time.perf_counter()
    await m.edit(embed=loading_embed("Measuring latency…", "Testing the gateway, Discord API and internet route."))   # a real API round-trip
    rtt = (time.perf_counter() - t) * 1000
    inet = await _tcp_ping()
    ws = ws_ms()
    tests = [("Gateway", ws), ("Discord API", rtt), ("Internet", inet)]
    worst = max((v for _, v in tests if v is not None), default=0)
    e = Embed(title="Latency report", color=LIME if worst < 200 else AMBER if worst < 350 else RED)
    rows = []
    for name, v in tests:
        dot, word = _lat(v)
        rows.append(f"{name:<12}{bar(min((v or 0) / 4, 100), 10)}  {('%4.0f ms' % v) if v is not None else '  — ms'}")
        e.add_field(name=f"{dot} {name}", value=f"`{ms(v)}`\n{word}", inline=True)
    e.description = "```\n" + "\n".join(rows) + "\n```"
    if FLEET["nodes"]:
        e.add_field(name="Nodes", value="\n".join(f"{'🟢' if n['ok'] else '🔴'} **{n['name']}** · `{ms(n['ms'])}`" for n in FLEET["nodes"]), inline=False)
    brand(e)
    await loading_done(m, e, gif="online" if worst < 350 else "offline", min_wait=1.2, t0=t0)


def build_status():
    hu, ld, hm, hd, hc = host_uptime(), host_load(), host_mem(), host_disk(), FLEET.get("cpu")
    t, c, r, x = FLEET["total"], FLEET["cap"], FLEET["running"], FLEET["expired"]
    e = Embed(title=f"⏱️  {BRAND} Status", color=LIME)
    e.description = f"🟢 **All systems operational**\n```\nINSTANCES {bar(t / c * 100 if c else 0, 12)} {t}/{c}\nONLINE    {bar(r / t * 100 if t else 0, 12)} {r}\n```"
    e.add_field(name="🤖 Bot uptime", value=f"`{dur(time.time() - START_TIME)}`\nsince <t:{int(START_TIME)}:R>", inline=True)
    e.add_field(name="🖧 Host uptime", value=f"`{dur(hu)}`" if hu else "`n/a`", inline=True)
    e.add_field(name="📡 Latency", value=f"`{ms(ws_ms())}`", inline=True)
    e.add_field(name="🟢 Active", value=f"`{r}`", inline=True)
    e.add_field(name="📦 Remaining", value=f"`{max(c - t, 0)}` slots", inline=True)
    e.add_field(name="⌛ Expired", value=f"`{x}`", inline=True)
    sysrows = []
    if hc is not None:
        sysrows.append(f"CPU   {bar(hc, 12)} {hc:.0f}%")
    if hm:
        sysrows.append(f"RAM   {bar(hm[0] / hm[1] * 100, 12)} {hm[0]:.1f}/{hm[1]:.1f} GB")
    if hd:
        sysrows.append(f"DISK  {bar(hd[0] / hd[1] * 100, 12)} {hd[0]:.0f}/{hd[1]:.0f} GB")
    if ld:
        sysrows.append(f"LOAD  {' / '.join(f'{v:.2f}' for v in ld)}")
    if sysrows:
        e.add_field(name="🖥️ Host", value="```\n" + "\n".join(sysrows) + "\n```", inline=False)
    e.add_field(name="🧩 Runtime", value=f"Python `{platform.python_version()}` • discord.py `{discord.__version__}` • `{platform.machine()}`", inline=False)
    if gif_exists("banner"):
        e.set_image(url="attachment://banner.gif")
    return brand(e)


@bot.command(name="uptime", aliases=["status", "stats"])
async def uptime(ctx):
    """Live status: the timers tick every second for 10 minutes."""
    t0 = time.time()
    msg = await loading_send(ctx, "Checking status…", "Reading host and VPS numbers.")
    await refresh_fleet()
    FLEET["cpu"] = host_cpu() or FLEET.get("cpu")
    await loading_done(msg, build_status(), banner=True, min_wait=1.2, t0=t0)
    end = time.time() + 600
    nxt = time.time()
    while time.time() < end:
        nxt += 1
        await asyncio.sleep(max(0.0, nxt - time.time()))       # fixed 1s grid -> no drift
        if nxt < time.time() - 1:
            nxt = time.time()                                  # fell behind (rate limit): skip ahead, don't burst
        try:
            await msg.edit(embed=build_status())
        except discord.NotFound:
            return
        except Exception:
            log.debug("uptime live edit failed", exc_info=True)


def _checking_embed(who):
    e = Embed(title="Checking your VPS…", color=LIME,
                      description=f"Looking up the servers linked to {who.mention}.\nThis only takes a moment.")
    if gif_exists("loading"):
        e.set_thumbnail(url="attachment://loading.gif")
    return brand(e)


def _no_vps_embed(who):
    free = get_set("free_enabled", "0") == "1"
    e = Embed(title="No VPS on this account", color=GRAY,
                      description=f"{who.mention}, there is no server linked to you yet.")
    e.add_field(name="How to get one",
                value=(f"• Run `{PREFIX}deploy` to claim a free VPS\n" if free else "") +
                      "• Ask an admin to create one for you",
                inline=False)
    return brand(e)


async def _show_panel(msg, v, panel):
    """Turn the 'checking' message into the live VPS panel (swaps the loading GIF for the status GIF)."""
    e, key = await build_panel(v, 0)
    kw = {"embed": e, "view": panel}
    if gif_exists(key):
        e.set_thumbnail(url=f"attachment://{key}.gif")
        kw["attachments"] = [gif_file(key)]
    else:
        kw["attachments"] = []
    await msg.edit(**kw)
    PANEL_GIF[msg.id] = key
    panel.start_live(msg)


@bot.command(name="manage")
async def manage(ctx):
    target = ctx.author          # everyone (admins too) can only open THEIR OWN panel
    msg = await ctx.send(embed=_checking_embed(target), **({"file": gif_file("loading")} if gif_exists("loading") else {}))
    t0 = time.time()
    rows = q("SELECT * FROM vps WHERE owner=? ORDER BY rowid", target.id)
    await asyncio.sleep(max(0.0, 1.2 - (time.time() - t0)))      # let the loading GIF be seen
    if not rows:
        return await msg.edit(embed=_no_vps_embed(target), attachments=[])
    v = rows[0]
    if len(rows) > 1:
        opts = [discord.SelectOption(label=f"VPS #{n} • {r['id']}", description=f"{OS_NAME.get(r['image'], r['image'])} • {r['ram']}GB / {r['cpu']}c / {r['disk']}GB", value=r["id"], emoji="🖥️")
                for n, r in enumerate(rows, 1)]
        pv = Picker(ctx.author.id, "Select a VPS to manage", opts)
        await msg.edit(embed=note("Which VPS?", f"You have **{len(rows)}** servers. Pick the one to manage.", chrome=False), view=pv, attachments=[])
        vid = await pv.wait_value()
        if not vid:
            return await msg.delete()
        v = get_vps(vid)
    panel = Panel(v["id"], target.id, admin_view=is_admin(ctx.author))
    await _show_panel(msg, v, panel)


@bot.command(name="list")
async def list_cmd(ctx, user: discord.User = None):
    t0 = time.time()
    lm = await loading_send(ctx, "Loading VPS list…", "Checking which servers are online.")
    admin = is_admin(ctx.author)
    if user and admin:
        rows = q("SELECT * FROM vps WHERE owner=? ORDER BY rowid", user.id)
    elif admin:
        rows = q("SELECT * FROM vps ORDER BY rowid")
    else:
        rows = q("SELECT * FROM vps WHERE owner=? ORDER BY rowid", ctx.author.id)
    if not rows:
        return await loading_done(lm, note("No VPS found", "Nothing to show here yet."), min_wait=1.0, t0=t0)
    procs = await scan()
    lines = []
    for r in rows:
        dot = "🟢" if procs.get(f"vps-{r['id']}") else "🔴"
        lines.append(f"{dot} `{r['id']}` <@{r['owner']}> • {OS_NAME.get(r['image'], r['image'])} • `{r['ram']}GB/{r['cpu']}c/{r['disk']}GB` • node {r['node_id']} • {exp_rel(r)}")
    text, shown = "", 0
    for ln in lines:
        if len(text) + len(ln) > 3600:
            break
        text += ln + "\n"
        shown += 1
    if shown < len(lines):
        text += f"… and **{len(lines) - shown}** more"
    e = Embed(title=f"🖥️  VPS List  •  {len(rows)}", description=text, color=LIME)
    if not admin:
        e.add_field(name="📦 Your limit", value=f"`{len(rows)}/{user_limit(ctx.author.id)}` VPS", inline=False)
    await loading_done(lm, brand(e), min_wait=1.0, t0=t0)


@bot.command(name="create")
@admin_only
async def create(ctx, ram: int, cpu: int, storage: int, user: discord.User, days: int = None):
    if min(ram, cpu, storage) < 1 or (days is not None and days < 0):
        return await ctx.send(embed=caution("Check your numbers", "RAM, CPU and storage must be at least 1."))
    await deploy_flow(ctx, user, ram, cpu, storage, days=days)


@bot.command(name="create-dedi", aliases=["creatededi"])
@admin_only
async def create_dedi(ctx, ram: int, cpu: int, storage: int, user: discord.User, days: int = None):
    if min(ram, cpu, storage) < 1 or (days is not None and days < 0):
        return await ctx.send(embed=caution("Wrong usage", f"`{PREFIX}create-dedi <ram> <cpu> <storage> @user [days]`"))
    host = len(os.sched_getaffinity(0))
    if cpu > host:
        return await ctx.send(embed=bad("Too many cores", f"This server has **{host}** cores."))
    await deploy_flow(ctx, user, ram, cpu, storage, days=days, dedi=True)


@tasks.loop(seconds=2)
async def dedi_task():
    procs = await scan()
    for v in q("SELECT * FROM vps WHERE dedi=1"):
        try:
            if os.path.isdir(rootfs(v)):
                await asyncio.to_thread(_dedi_write_sync, v, procs.get(cname(v), []))
                used = DISK_CACHE.get(v["id"], (0, None))
                if time.time() - used[0] > 60:
                    rc, o, _ = await run("du", "-sk", rootfs(v), timeout=60)
                    if o.split()[:1] and o.split()[0].isdigit():
                        used = DISK_CACHE[v["id"]] = (time.time(), int(o.split()[0]) / 1048576)
                if used[1] is not None:
                    _dedi_df_sync(v, used[1])
        except Exception:
            log.warning("dedi refresh failed for %s", v["id"], exc_info=True)


@bot.command(name="deploy")
async def deploy(ctx):
    if get_set("free_enabled", "0") != "1":
        return await ctx.send(embed=bad("Free deploy is off", "Free deploy is currently disabled by the admins."))
    limit = int(get_set("free_limit", "1"))
    if q("SELECT COUNT(*) c FROM vps WHERE owner=? AND free=1", ctx.author.id)[0]["c"] >= limit:
        return await ctx.send(embed=bad("Limit reached", f"You can only deploy {limit} free VPS."))
    await deploy_flow(ctx, ctx.author, int(get_set("free_ram", "2")), int(get_set("free_cpu", "1")), int(get_set("free_disk", "10")), free=True)


@bot.group(name="freedeploy", invoke_without_command=True)
async def freedeploy(ctx):
    on = get_set("free_enabled", "0") == "1"
    await ctx.send(embed=note("Free Deploy", f"**Status:** {'🟢 Enabled' if on else '🔴 Disabled'}\n"
                              f"**Spec:** {get_set('free_ram', '2')} GB RAM • {get_set('free_cpu', '1')} CPU • {get_set('free_disk', '10')} GB disk\n"
                              f"**Limit per user:** {get_set('free_limit', '1')}"))


@freedeploy.command(name="enable")
@admin_only
async def fd_enable(ctx):
    put_set("free_enabled", "1")
    await ctx.send(embed=good("Free deploy enabled", f"Everyone can now use `{PREFIX}deploy`."))


@freedeploy.command(name="disable")
@admin_only
async def fd_disable(ctx):
    put_set("free_enabled", "0")
    await ctx.send(embed=bad("Free deploy disabled", f"`{PREFIX}deploy` is turned off."))


@freedeploy.command(name="spec")
@admin_only
async def fd_spec(ctx, ram: int, cpu: int, disk: int):
    if min(ram, cpu, disk) < 1:
        return await ctx.send(embed=caution("Check your numbers", "Values must be at least 1."))
    put_set("free_ram", ram); put_set("free_cpu", cpu); put_set("free_disk", disk)
    await ctx.send(embed=good("Free spec updated", f"{ram} GB RAM • {cpu} CPU • {disk} GB disk"))


@freedeploy.command(name="limit")
@admin_only
async def fd_limit(ctx, n: int):
    put_set("free_limit", max(1, n))
    await ctx.send(embed=good("Limit updated", f"Max {max(1, n)} free VPS per user."))


@bot.command(name="delete-vps", aliases=["deletevps"])
@admin_only
async def delete_vps(ctx, user: discord.User, vps_id: str):
    v = find_vps(user.id, vps_id)
    if not v:
        return await ctx.send(embed=bad("Not found", f"{user.mention} has no VPS `{vps_id}`."))
    m = await ctx.send(embed=note("Deleting…", f"{SPIN[0]} removing `{v['id']}`", chrome=False))
    await destroy(v)
    ex("DELETE FROM vps WHERE id=?", v["id"])
    poke()
    await m.edit(embed=good("VPS Deleted", f"`{v['id']}` owned by {user.mention} was removed."))


@bot.command(name="renew")
@admin_only
async def renew(ctx, vps_id: str, days: int):
    v = get_vps(vps_id)
    if not v:
        return await ctx.send(embed=bad("Not found", "No VPS with that ID."))
    base = max(now(), datetime.fromisoformat(v["expires"])) if v["expires"] else now()
    ex("UPDATE vps SET expires=? WHERE id=?", (base + timedelta(days=days)).isoformat(), vps_id)
    poke()
    await ctx.send(embed=good("Renewed", f"`{vps_id}` extended by **{days} days** • expires {exp_rel(get_vps(vps_id))}"))


@bot.command(name="editvps")
@admin_only
async def editvps(ctx, vps_id: str, ram: int, cpu: int, disk: int):
    v = get_vps(vps_id)
    if not v:
        return await ctx.send(embed=bad("Not found", "No VPS with that ID."))
    if min(ram, cpu, disk) < 1:
        return await ctx.send(embed=caution("Check your numbers", "Values must be at least 1."))
    notes = await apply_edit(v, ram, cpu, disk)
    await ctx.send(embed=good("VPS updated", f"`{vps_id}` → **{ram} GB** RAM • **{cpu}** CPU • **{get_vps(vps_id)['disk']} GB** disk\n" + "\n".join(notes)))


@bot.command(name="userlimit")
@admin_only
async def userlimit(ctx, user: discord.User, n: str = None):
    if n is None:
        return await ctx.send(embed=note("User limit", f"{user.mention}: **{user_count(user.id)}/{user_limit(user.id)}** VPS"))
    if n.lower() == "reset":
        ex("DELETE FROM user_limits WHERE user_id=?", user.id)
        return await ctx.send(embed=good("Limit reset", f"{user.mention} now uses the default (**{get_set('default_limit', str(DEFAULT_LIMIT))}**)."))
    if not n.isdigit():
        return await ctx.send(embed=caution("Wrong usage", f"`{PREFIX}userlimit @user <number|reset>`"))
    ex("INSERT INTO user_limits(user_id,max_vps) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET max_vps=excluded.max_vps", user.id, int(n))
    await ctx.send(embed=good("Limit set", f"{user.mention} can have up to **{n}** VPS (has {user_count(user.id)})."))


@bot.command(name="defaultlimit")
@admin_only
async def defaultlimit(ctx, n: int = None):
    if n is None:
        return await ctx.send(embed=note("Default limit", f"**{get_set('default_limit', str(DEFAULT_LIMIT))}** VPS per user (admins exempt)."))
    put_set("default_limit", max(0, n))
    await ctx.send(embed=good("Default limit updated", f"Everyone without a custom limit: **{max(0, n)}** VPS."))


@bot.command(name="dashboard")
@admin_only
async def dashboard(ctx, action: str = ""):
    items = [x for x in get_set("dashboards", "").split(",") if ":" in x]
    if action == "stop":
        put_set("dashboards", ",".join(x for x in items if not x.startswith(f"{ctx.channel.id}:")))
        return await ctx.send(embed=good("Dashboards stopped", "Live dashboards in this channel stopped (delete the message to remove it)."))
    t0 = time.time()
    m = await loading_send(ctx, "Starting dashboard…", "Collecting live fleet data.")
    await refresh_fleet()
    FLEET["cpu"] = FLEET.get("cpu") or host_cpu()
    await loading_done(m, build_dashboard(), banner=True, min_wait=1.2, t0=t0)
    put_set("dashboards", ",".join(items + [f"{ctx.channel.id}:{m.id}"]))


@bot.command(name="purge-protect")
@admin_only
async def purge_protect(ctx, vps_id: str, state: str):
    if not get_vps(vps_id):
        return await ctx.send(embed=bad("Not found", "No VPS with that ID."))
    on = state.lower() in ("on", "enable", "1")
    ex("UPDATE vps SET purge=? WHERE id=?", 1 if on else 0, vps_id)
    await ctx.send(embed=good("Purge protection", f"`{vps_id}` → {'🔐 **enabled**' if on else '🔓 **disabled**'}"))


@bot.command(name="admin-add", aliases=["adminadd"])
@admin_only
async def admin_add(ctx, user: discord.User):
    if user.bot:
        return await ctx.send(embed=caution("Not allowed", "You can't make a bot an admin."))
    if is_admin_id(user.id):
        return await ctx.send(embed=caution("Already admin", f"{user.mention} is already an admin."))
    ex("INSERT INTO admins(user_id,added_by,added_at) VALUES(?,?,?)", user.id, ctx.author.id, now().isoformat())
    await ctx.send(embed=good("Admin added", f"{user.mention} is now an admin.\nAdded by {ctx.author.mention}."))


@bot.command(name="admin-remove", aliases=["adminremove"])
@admin_only
async def admin_remove(ctx, user: discord.User):
    if user.id in ADMIN_IDS:
        return await ctx.send(embed=bad("Owner admin", "That user is an owner admin (set in `.env`) and can't be removed from chat."))
    if not q("SELECT 1 FROM admins WHERE user_id=?", user.id):
        return await ctx.send(embed=bad("Not an admin", f"{user.mention} is not a chat-added admin."))
    ex("DELETE FROM admins WHERE user_id=?", user.id)
    await ctx.send(embed=good("Admin removed", f"{user.mention} is no longer an admin."))


@bot.command(name="admin-list", aliases=["adminlist"])
@admin_only
async def admin_list(ctx):
    owners = [f"👑 <@{i}> • owner" for i in sorted(ADMIN_IDS)]
    added = [f"🛡️ <@{r['user_id']}> • added by <@{r['added_by']}>" for r in q("SELECT * FROM admins ORDER BY rowid")]
    await ctx.send(embed=note("Admins", "\n".join(owners + added) or "No admins."))


@bot.command(name="node-add")
@admin_only
async def node_add(ctx, name: str, host: str = "local", max_vps: int = 50):
    """proot edition only runs VPS on this machine, so only 'local' nodes exist."""
    if host.lower() != "local":
        return await ctx.send(embed=bad("Remote nodes unsupported", "The proot edition runs VPS on this machine only. Use `local`."))
    ex("INSERT INTO nodes(name,host,max_vps) VALUES(?,?,?)", name, "", max_vps)
    poke()
    await ctx.send(embed=good("Node added", f"`{name}` (local, max {max_vps})"))


@bot.command(name="node-list")
@admin_only
async def node_list(ctx):
    t0 = time.time()
    nm = await loading_send(ctx, "Loading nodes…", "Probing each node.")
    await refresh_fleet()
    lines = []
    for n in q("SELECT * FROM nodes"):
        used = q("SELECT COUNT(*) c FROM vps WHERE node_id=?", n["id"])[0]["c"]
        lines.append(f"`{n['id']}` **{n['name']}** • `{n['host'] or 'local'}`\n`{bar(used / n['max_vps'] * 100 if n['max_vps'] else 0, 14)}` {used}/{n['max_vps']}")
    await loading_done(nm, note("Nodes", "\n\n".join(lines)), min_wait=1.0, t0=t0)


@bot.command(name="node-limit", aliases=["nodelimit"])
@admin_only
async def node_limit(ctx, node_id: int, max_vps: int = None):
    """node-limit <node_id> <new_max>  - change a node's VPS capacity (the '50' in 'x/50')"""
    nd = get_node(node_id)
    if not nd:
        return await ctx.send(embed=bad("Node not found", f"No node with ID `{node_id}`. Use `{PREFIX}node-list`."))
    used = q("SELECT COUNT(*) c FROM vps WHERE node_id=?", node_id)[0]["c"]
    if max_vps is None:
        return await ctx.send(embed=note("Node limit", f"**{nd['name']}**: `{used}/{nd['max_vps']}` VPS\nChange it with `{PREFIX}node-limit {node_id} <number>`."))
    if max_vps < 1:
        return await ctx.send(embed=caution("Check your numbers", "Limit must be at least 1."))
    if max_vps < used:
        return await ctx.send(embed=caution("Too low", f"**{nd['name']}** already has **{used}** VPS. Choose **{used}** or more (or delete some VPS first)."))
    ex("UPDATE nodes SET max_vps=? WHERE id=?", max_vps, node_id)
    await refresh_fleet()
    poke()
    await ctx.send(embed=good("Node limit updated", f"**{nd['name']}** capacity: `{nd['max_vps']}` → `{max_vps}` (using {used})."))


@bot.command(name="slotlimit", aliases=["slots", "slot-limit"])
@admin_only
async def slotlimit(ctx, action: str = "", amount: int = None, node_id: int = None):
    """slotlimit [set|add|remove <n> [node_id]] - total VPS slots (the '50' in 'x/50')"""
    nodes = q("SELECT * FROM nodes ORDER BY id")
    nd = get_node(node_id) if node_id else (nodes[0] if nodes else None)
    if not nd:
        return await ctx.send(embed=bad("No node", f"No node found. Use `{PREFIX}node-list`."))
    used = q("SELECT COUNT(*) c FROM vps WHERE node_id=?", nd["id"])[0]["c"]
    action = action.lower()
    if action not in ("set", "add", "remove") or amount is None:
        total, cap = len(q("SELECT id FROM vps")), sum(n["max_vps"] for n in nodes)
        e = note("Slot limit", f"**{BRAND}** has `{total}/{cap}` slots in use.\n```\nSLOTS {bar(total / cap * 100 if cap else 0, 14)} {total}/{cap}\n```")
        e.add_field(name="Change it", inline=False,
                    value=(f"`{PREFIX}slotlimit set 50` – set the limit to 50\n"
                           f"`{PREFIX}slotlimit add 10` – add 10 slots\n"
                           f"`{PREFIX}slotlimit remove 10` – remove 10 slots\n"
                           f"Add a node id at the end to target a node (default: **{nd['name']}**)."))
        return await ctx.send(embed=e)
    new = amount if action == "set" else nd["max_vps"] + amount if action == "add" else nd["max_vps"] - amount
    if new < 1:
        return await ctx.send(embed=caution("Check your numbers", "The limit must be at least 1."))
    if new < used:
        return await ctx.send(embed=caution("Too low", f"**{nd['name']}** already has **{used}** VPS. Choose **{used}** or more, or delete some VPS first."))
    old = nd["max_vps"]
    ex("UPDATE nodes SET max_vps=? WHERE id=?", new, nd["id"])
    await refresh_fleet()
    poke()
    await ctx.send(embed=good("Slot limit updated", f"**{nd['name']}**: `{old}` → `{new}` slots ({used} in use, {new - used} free)."))


@bot.command(name="node-remove")
@admin_only
async def node_remove(ctx, node_id: int):
    if q("SELECT 1 FROM vps WHERE node_id=?", node_id):
        return await ctx.send(embed=bad("Node in use", "Node still has VPS on it."))
    ex("DELETE FROM nodes WHERE id=?", node_id)
    poke()
    await ctx.send(embed=good("Node removed"))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set DISCORD_TOKEN in your .env file")
    try:
        _make_assets()                      # animated GIFs (first start only, ~1s)
    except Exception:
        log.exception("GIF generation failed - continuing without animated GIFs")
    bot.run(TOKEN)
