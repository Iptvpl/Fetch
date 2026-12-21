import os
import re
import json
import time
import base64
import atexit
import socket
import subprocess
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import gspread
from google.oauth2.service_account import Credentials
from github import Github

# ============================================================
# CONFIG
# ============================================================

SHEET_URL = "https://docs.google.com/spreadsheets/d/1vq10cvHNA1lrB0MqVTYDbTKJ-v2sTHaD7qybUK2ZLm4/edit#gid=2132066748"
WORKSHEET_NAME = "Sheet3"

CREDS_FILE = os.environ.get(
    "GOOGLE_CREDENTIALS_FILE",
    "credentials.json"
)

SITE_URL = "http://172.19.178.180/index.php"
BASE_URL = "http://172.19.178.180/"

COL_LABEL = "A"
COL_LINK = "B"
COL_URL = "C"
COL_NAME = "D"

START_ROW = 2

ALIASES = {
    "NATGEO": "National Geographic",
    "NATGEO WILD": "Nat Geo Wild",
}

LOCAL_FILE_PATH = os.environ.get("OUTPUT_M3U", "ctv.m3u")

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO_FULL_NAME = os.environ.get(
    "GITHUB_REPOSITORY",
    "Iptvpl/Fetch"
)

BRANCH = "main"
GIT_FILE_NAME = "ctv.m3u"
LOG_FILE_NAME = "ctv_log.txt"

MAX_WORKERS = 5
HTTP_TIMEOUT = 20
HTTP_RETRIES = 3
SHEET_RETRIES = 5

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,"
        "application/xml;q=0.9,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

ENCODED_RE = re.compile(r'encodedUrl\s*=\s*"([^"]+)"')
ENCRYPTED_DATA_RE = re.compile(
    r'encryptedData\s*=\s*"([^"]+)"'
)

# ============================================================
# SOCKS PROXY
# ============================================================

SOCKS_URL = os.environ.get("SOCKS_URL", "")

PROXY_START_CMD = ""
PROXY_STOP_CMD = ""

PROXY_WAIT_SEC = 20
PROXY_VERIFY = SITE_URL

SESSION = None


def _parse_socks_endpoint(url):
    p = urlparse(url)
    return p.hostname or "127.0.0.1", p.port or 1080


def _wait_for_port(host, port, timeout=20):
    start = time.time()

    while time.time() - start < timeout:
        try:
            with socket.create_connection(
                (host, port),
                timeout=1
            ):
                return True

        except OSError:
            time.sleep(0.5)

    return False


class SocksProxy:

    def __init__(
        self,
        url,
        start_cmd="",
        stop_cmd="",
        wait_sec=20,
        verify_url=""
    ):
        self.url = url
        self.start_cmd = start_cmd
        self.stop_cmd = stop_cmd
        self.wait_sec = wait_sec
        self.verify_url = verify_url

        self.proc = None
        self.session = None
        self._stopped = False

    def start(self):
        global SESSION

        # Start local proxy client if configured
        if self.start_cmd:

            print(f"[proxy] launching client: {self.start_cmd}")

            kwargs = {}

            if os.name == "nt":
                kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                )

            self.proc = subprocess.Popen(
                self.start_cmd,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **kwargs
            )

            atexit.register(self.stop)

            host, port = _parse_socks_endpoint(self.url)

            print(
                f"[proxy] waiting for {host}:{port} "
                f"(up to {self.wait_sec}s)"
            )

            if not _wait_for_port(
                host,
                port,
                timeout=self.wait_sec
            ):
                print(f"[proxy] ERROR: {host}:{port} never opened")
                self.stop()
                raise SystemExit(1)

        # Open SOCKS5 session
        if not self.url:

            print("[proxy] no SOCKS_URL set — direct connection")

            self.session = requests.Session()
            self.session.headers.update(HEADERS)

            SESSION = self.session
            return

        print("[proxy] opening SOCKS5 session")

        self.session = requests.Session()
        self.session.headers.update(HEADERS)

        self.session.proxies.update({
            "http": self.url,
            "https": self.url
        })

        SESSION = self.session

        # Verify proxy connection
        if self.verify_url:

            print(f"[proxy] verify: {self.verify_url}")

            try:
                r = self.session.get(
                    self.verify_url,
                    timeout=HTTP_TIMEOUT
                )

                print(
                    f"[proxy] HTTP {r.status_code}, "
                    f"{len(r.content)} bytes"
                )

                if r.status_code != 200:
                    raise RuntimeError(
                        f"HTTP status {r.status_code}"
                    )

            except Exception as e:

                print(f"[proxy] verification failed: {e}")

                self.stop()
                raise SystemExit(1)

        print("[proxy] SOCKS5 ready")

    def stop(self):

        if self._stopped:
            return

        self._stopped = True

        if self.session:

            print("[proxy] closing session")

            try:
                self.session.close()

            except Exception as e:
                print(f"[proxy] session close error: {e}")

        if self.stop_cmd:

            print("[proxy] stopping client")

            try:
                subprocess.run(
                    self.stop_cmd,
                    shell=True,
                    timeout=10,
                    capture_output=True
                )

            except Exception as e:
                print(f"[proxy] stop_cmd failed: {e}")

        elif self.proc:

            print(f"[proxy] terminating client pid {self.proc.pid}")

            try:

                if os.name == "nt":

                    subprocess.run(
                        [
                            "taskkill",
                            "/F",
                            "/T",
                            "/PID",
                            str(self.proc.pid)
                        ],
                        capture_output=True,
                        timeout=10
                    )

                else:

                    self.proc.terminate()
                    self.proc.wait(timeout=10)

            except Exception as e:

                print(f"[proxy] kill failed: {e}")

                try:
                    self.proc.kill()
                except Exception:
                    pass

        print("[proxy] session closed")


# ============================================================
# HELPERS
# ============================================================

def col_idx(letter):
    return ord(letter) - ord("A") + 1


def clean_url(url):

    if not url:
        return None

    if "embed.html" not in url:
        return url

    return url.replace(
        "embed.html",
        "index.m3u8"
    ).split("&")[0]


# ============================================================
# STAGE 1 — MATCH NAMES → COLUMN B
# ============================================================

def normalize(s):

    s = s.upper().strip()

    s = re.sub(r'[\s\-\.]*HD\+?$', '', s)
    s = re.sub(r'[\.\-_]', ' ', s)
    s = s.replace("+", " PLUS ")
    s = re.sub(r'\s+', ' ', s).strip()

    return s


def compact(s):
    return re.sub(r'[\s\-\.]', '', s.upper())


def fetch_site_channels():

    print(f"[*] Fetching {SITE_URL}")

    r = SESSION.get(SITE_URL, timeout=15)
    r.raise_for_status()

    m = ENCRYPTED_DATA_RE.search(r.text)

    if not m:
        raise SystemExit(
            "[!] encryptedData blob not found on index.php"
        )

    data = json.loads(
        base64.b64decode(m.group(1)).decode("utf-8")
    )

    index = {}
    total = 0

    for _group, items in data.items():

        for ch in items:

            name = ch.get("channelName", "").strip()
            cid = ch.get("channelId", "").strip()

            if not (name and cid):
                continue

            url = f"{BASE_URL}play.php?id={cid}"

            total += 1

            for k in {name.upper(), normalize(name)}:

                if not k:
                    continue

                index.setdefault(k, [])

                if (name, url) not in index[k]:
                    index[k].append((name, url))

    print(f"[+] Loaded {total} channels from site")

    return index


def find_match(want, index, used_urls):

    want_u = want.upper()
    want_n = normalize(want)
    want_c = compact(want)

    def pick(candidates):

        unused = [
            c for c in candidates
            if c[1] not in used_urls
        ]

        if not unused:
            return None

        for n, u in unused:
            if n.upper() == want_u:
                return n, u

        for n, u in unused:
            if normalize(n) == want_n:
                return n, u

        return unused[0]

    for key in (want_u, want_n):

        if key in index:

            m = pick(index[key])

            if m:
                return m

    if want_n in ALIASES:

        a = normalize(ALIASES[want_n])

        if a in index:

            m = pick(index[a])

            if m:
                return m

    for k, vs in index.items():

        if compact(k) == want_c and want_c:

            m = pick(vs)

            if m:
                return m

    subs = []

    for k, vs in index.items():

        if want_n in k or k in want_n:

            for v in vs:

                if v[1] not in used_urls:
                    subs.append((k, v))

    if subs:

        return min(
            subs,
            key=lambda kv: abs(
                len(kv[0]) - len(want_n)
            )
        )[1]

    best = None
    best_score = 0.0

    for k, vs in index.items():

        for v in vs:

            if v[1] in used_urls:
                continue

            score = SequenceMatcher(
                None,
                want_n,
                k
            ).ratio()

            if score > best_score:

                best_score = score
                best = v

    if best_score >= 0.85:
        return best

    return None


# ============================================================
# STAGE 2 — EXTRACT INDEX.M3U8 → COLUMN C
# ============================================================

def extract_embed_url(html):

    m = ENCODED_RE.search(html)

    if not m:
        return None

    try:

        decoded = base64.b64decode(
            m.group(1)
        ).decode("utf-8")

    except Exception:
        return None

    if "embed.html" not in decoded:
        return None

    return clean_url(decoded)


def fetch_embed_url(link):

    for attempt in range(HTTP_RETRIES):

        try:

            r = SESSION.get(
                link,
                timeout=HTTP_TIMEOUT
            )

            if r.status_code == 200:
                return extract_embed_url(r.text)

            if attempt < HTTP_RETRIES - 1:
                time.sleep(1)

        except Exception:

            if attempt < HTTP_RETRIES - 1:
                time.sleep(1)

    return None


# ============================================================
# GOOGLE SHEETS
# ============================================================

def get_worksheet():

    if not os.path.exists(CREDS_FILE):

        raise SystemExit(
            f"[!] Google service-account JSON not found: {CREDS_FILE}"
        )

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]

    creds = Credentials.from_service_account_file(
        CREDS_FILE,
        scopes=scopes
    )

    client = gspread.authorize(creds)

    sh = client.open_by_url(SHEET_URL)
    ws = sh.worksheet(WORKSHEET_NAME)

    print(f"[+] Using sheet: {ws.title}")

    return ws


def read_column(ws, letter):

    vals = ws.col_values(col_idx(letter))

    out = {}

    for i, v in enumerate(vals, start=1):

        if i < START_ROW:
            continue

        out[i] = (v or "").strip()

    return out


def batch_write(ws, letter, updates):

    if not updates:
        return True

    col = col_idx(letter)

    cells = [
        gspread.Cell(
            row=r,
            col=col,
            value=v
        )
        for r, v in updates.items()
    ]

    for attempt in range(SHEET_RETRIES):

        try:

            ws.update_cells(
                cells,
                value_input_option="USER_ENTERED"
            )

            print(
                f"[sheet] wrote {len(cells)} "
                f"cells to column {letter}"
            )

            return True

        except gspread.exceptions.APIError as e:

            msg = str(e)

            if (
                "429" in msg
                or "Quota" in msg
                or "rate" in msg.lower()
            ):

                wait = 2 ** attempt

                print(
                    f"[sheet] rate limit, retry in {wait}s"
                )

                time.sleep(wait)

            else:

                print(f"[sheet] API error: {e}")
                return False

        except Exception as e:

            print(f"[sheet] update failed: {e}")
            return False

    return False


# ============================================================
# GITHUB PUSH + NEWEST-FIRST LOG
# ============================================================

def push_to_github(file_path):

    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is empty.")

    if not os.path.isfile(file_path):

        raise FileNotFoundError(
            f"M3U output file does not exist: {file_path}"
        )

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    if not content.strip():

        raise RuntimeError(
            f"M3U output file is empty: {file_path}"
        )

    print(f"[github] repository: {REPO_FULL_NAME}")
    print(f"[github] branch: {BRANCH}")

    g = Github(GITHUB_TOKEN)
    repo = g.get_repo(REPO_FULL_NAME)

    from github.GithubException import GithubException

    # --------------------------------------------------------
    # UPLOAD PLAYLIST
    # --------------------------------------------------------

    try:

        existing = repo.get_contents(
            GIT_FILE_NAME,
            ref=BRANCH
        )

    except GithubException as e:

        if e.status != 404:
            raise

        repo.create_file(
            GIT_FILE_NAME,
            "Create IPTV playlist",
            content,
            branch=BRANCH
        )

        print(f"[github] created {GIT_FILE_NAME}")

    else:

        repo.update_file(
            GIT_FILE_NAME,
            "Update IPTV playlist",
            content,
            existing.sha,
            branch=BRANCH
        )

        print(f"[github] updated {GIT_FILE_NAME}")

    # --------------------------------------------------------
    # UPDATE LOG — NEWEST FIRST
    # --------------------------------------------------------

    tz = timezone(timedelta(hours=6))

    run_time = datetime.now(tz).strftime(
        "%Y-%m-%d %I:%M:%S %p"
    )

    new_line = f"{run_time} - Script ran"

    try:

        log_file = repo.get_contents(
            LOG_FILE_NAME,
            ref=BRANCH
        )

        old_content = (
            log_file.decoded_content
            .decode("utf-8")
            .strip()
        )

        old_lines = [
            line
            for line in old_content.splitlines()
            if line.strip()
        ]

        updated_content = (
            "\n".join([new_line] + old_lines) + "\n"
        )

        repo.update_file(
            LOG_FILE_NAME,
            "Add newest runtime log",
            updated_content,
            log_file.sha,
            branch=BRANCH
        )

        print(f"[github] updated {LOG_FILE_NAME}")

    except GithubException as e:

        if e.status != 404:
            raise

        repo.create_file(
            LOG_FILE_NAME,
            "Create runtime log",
            new_line + "\n",
            branch=BRANCH
        )

        print(f"[github] created {LOG_FILE_NAME}")


# ============================================================
# PIPELINE
# ============================================================

def run_all():

    ws = get_worksheet()

    labels = read_column(ws, COL_LABEL)
    existing_b = read_column(ws, COL_LINK)
    existing_c = read_column(ws, COL_URL)
    names = read_column(ws, COL_NAME)

    # --------------------------------------------------------
    # STAGE 1 — MATCH CHANNELS
    # --------------------------------------------------------

    print()
    print("=" * 60)
    print("STAGE 1: matching names → column B")
    print("=" * 60)

    site_index = fetch_site_channels()

    used_urls = set()
    b_updates = {}

    matched = 0
    missing = 0

    for row, name in sorted(names.items()):

        if not name:
            continue

        hit = find_match(
            name,
            site_index,
            used_urls
        )

        if hit:

            _, url = hit

            used_urls.add(url)

            b_updates[row] = url
            matched += 1

        else:

            b_updates[row] = "NOT FOUND"
            missing += 1

    print(
        f"[match] matched={matched} "
        f"not_found={missing}"
    )

    batch_write(ws, COL_LINK, b_updates)

    b_final = {
        **existing_b,
        **b_updates
    }

    # --------------------------------------------------------
    # STAGE 2 — EXTRACT PLAYLIST URLS
    # --------------------------------------------------------

    print()
    print("=" * 60)
    print("STAGE 2: extracting index.m3u8 → column C")
    print("=" * 60)

    to_fetch = [
        (r, u)
        for r, u in sorted(b_final.items())
        if u.startswith("http")
    ]

    print(
        f"[extract] fetching {len(to_fetch)} play.php URLs"
    )

    c_updates = {}

    if to_fetch:

        with ThreadPoolExecutor(
            max_workers=MAX_WORKERS
        ) as ex:

            futures = {
                ex.submit(fetch_embed_url, url): row
                for row, url in to_fetch
            }

            for fut in as_completed(futures):

                row = futures[fut]

                try:

                    result = fut.result()

                except Exception as e:

                    print(
                        f"[extract] Row {row} exception: {e}"
                    )

                    continue

                if result:

                    c_updates[row] = result

                    print(f"[extract] Row {row} OK")

                else:

                    print(f"[extract] Row {row} failed")

    print(
        f"[extract] extracted "
        f"{len(c_updates)}/{len(to_fetch)}"
    )

    batch_write(ws, COL_URL, c_updates)

    c_final = {
        **existing_c,
        **c_updates
    }

    # --------------------------------------------------------
    # STAGE 3 — BUILD M3U
    # --------------------------------------------------------

    print()
    print("=" * 60)
    print("STAGE 3: building ctv.m3u")
    print("=" * 60)

    lines = ["#EXTM3U"]

    for row in sorted(labels.keys()):

        label = labels[row]

        if not label:
            continue

        url = (
            clean_url(c_final.get(row, "").strip())
            or "No link found"
        )

        lines.append(label)
        lines.append(url)

    output_dir = os.path.dirname(
        os.path.abspath(LOCAL_FILE_PATH)
    )

    os.makedirs(
        output_dir,
        exist_ok=True
    )

    with open(
        LOCAL_FILE_PATH,
        "w",
        encoding="utf-8"
    ) as f:

        f.write("\n".join(lines) + "\n")

    print(
        f"[+] wrote {(len(lines) - 1) // 2} "
        f"entries to {LOCAL_FILE_PATH}"
    )

    # --------------------------------------------------------
    # STAGE 4 — GITHUB UPLOAD + LOG
    # --------------------------------------------------------

    print()
    print("=" * 60)
    print("STAGE 4: pushing to GitHub")
    print("=" * 60)

    push_to_github(LOCAL_FILE_PATH)

    print()
    print("[+] All operations completed successfully.")


# ============================================================
# MAIN — PROXY LIFECYCLE
# ============================================================

def main():

    if not SOCKS_URL:

        raise SystemExit(
            "[!] SOCKS_URL secret is missing. "
            "Add it to GitHub Actions secrets."
        )

    proxy = SocksProxy(
        url=SOCKS_URL,
        start_cmd=PROXY_START_CMD,
        stop_cmd=PROXY_STOP_CMD,
        wait_sec=PROXY_WAIT_SEC,
        verify_url=PROXY_VERIFY
    )

    try:

        proxy.start()
        run_all()

    finally:

        proxy.stop()


if __name__ == "__main__":
    main()