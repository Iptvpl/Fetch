import os
import re
import requests
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from github import Github
from github.GithubException import GithubException
from datetime import datetime, timedelta, timezone
import sys
import time

# ============================================================
# CONFIG
# ============================================================

BASE_DIR = os.environ.get("GITHUB_WORKSPACE", os.getcwd())

LOCAL_FILE_PATH = os.path.join(BASE_DIR, "tv.m3u")

CREDS_FILE = os.environ.get(
    "GOOGLE_CREDENTIALS_FILE",
    "credentials.json"
)

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")

REPO_FULL_NAME = os.environ.get(
    "GITHUB_REPOSITORY",
    "Iptvpl/Fetch"
)

BRANCH = "main"

GIT_FILE_NAME = "tv.m3u"
LOG_FILE_NAME = "log.txt"

SOCKS_URL = os.environ.get("SOCKS_URL", "")

API_URL = "http://10.99.99.99/api/channels"

# ============================================================
# TIMESTAMP
# ============================================================

def get_timestamp():
    tz = timezone(timedelta(hours=6))

    return datetime.now(tz).strftime(
        "%Y-%m-%d %I:%M:%S %p"
    )


# ============================================================
# STATUS TRACKING
# ============================================================

status = {
    "start_time": time.time(),
    "api": "Not attempted",
    "sheet_update": "Not attempted",
    "m3u_save": "Not attempted",
    "git_push": "Not attempted",
    "log_update": "Not attempted",
    "errors": []
}


# ============================================================
# GOOGLE CREDENTIALS
# ============================================================

if not os.path.exists(CREDS_FILE):

    msg = "credentials.json not found"

    status["errors"].append(msg)

    print(f"ERROR: {msg}")

    sys.exit(1)


# ============================================================
# GOOGLE SHEETS CONNECTION
# ============================================================

scope = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive"
]

try:

    creds = ServiceAccountCredentials.from_json_keyfile_name(
        CREDS_FILE,
        scope
    )

    client = gspread.authorize(creds)

    spreadsheet = client.open("Basnet IPTV")

    sheet2 = spreadsheet.worksheet("Sheet2")

    print("[+] Connected to Google Sheets")

except Exception as e:

    msg = f"Google Sheets connection failed: {e}"

    status["errors"].append(msg)

    print(f"ERROR: {msg}")

    sys.exit(1)


# ============================================================
# READ GOOGLE SHEETS
# ============================================================

try:

    col_a = sheet2.col_values(1)[1:]
    col_b = sheet2.col_values(2)[1:]

    print(f"[+] Loaded {len(col_a)} channel names")
    print(f"[+] Loaded {len(col_b)} channel IDs")

except Exception as e:

    msg = f"Google Sheets read failed: {e}"

    status["errors"].append(msg)

    print(f"ERROR: {msg}")

    sys.exit(1)


# ============================================================
# NORMALIZATION
# ============================================================

def normalize_id(s):

    if not s:
        return ""

    s = re.sub(r'[._\-]', ' ', s)

    s = re.sub(r'\s+', ' ', s)

    return s.strip().upper()


# ============================================================
# FETCH API
# ============================================================

id_to_url = {}

try:

    request_proxies = (
        {
            "http": SOCKS_URL,
            "https": SOCKS_URL
        }
        if SOCKS_URL
        else None
    )

    response = requests.get(
        API_URL,
        timeout=10,
        proxies=request_proxies
    )

    response.raise_for_status()

    channels = response.json()

    for ch in channels:

        raw_id = ch.get("id")
        url = ch.get("url")

        if raw_id and url:

            norm = normalize_id(raw_id)

            if norm not in id_to_url:

                id_to_url[norm] = url

    status["api"] = (
        f"OK - {len(channels)} channels, "
        f"{len(id_to_url)} mapped"
    )

    print(f"[+] API fetched: {status['api']}")

except Exception as e:

    status["api"] = f"Failed: {e}"

    status["errors"].append(f"API: {e}")

    print(f"API fetch failed: {e}")

    id_to_url = {}


# ============================================================
# MATCH IDs AND BUILD LINKS
# ============================================================

col_c_links = []

unmatched = []

for idx, raw_id in enumerate(col_b):

    if not raw_id.strip():

        col_c_links.append("")

        continue

    norm = normalize_id(raw_id)

    url = id_to_url.get(norm)

    if url:

        col_c_links.append(url)

    else:

        col_c_links.append("")

        unmatched.append(
            (idx + 2, raw_id, norm)
        )


if unmatched:

    print(
        f"[!] {len(unmatched)} IDs unmatched"
    )

    print(
        "[!] First 5 unmatched: "
        + ", ".join(
            [
                f"Row{r}: '{i}'"
                for r, i, _ in unmatched[:5]
            ]
        )
    )

else:

    print("[+] All IDs matched")


# ============================================================
# UPDATE GOOGLE SHEETS COLUMN C
# ============================================================

try:

    values = [
        [v]
        for v in col_c_links
    ]

    if values:

        range_name = f"C2:C{len(col_c_links) + 1}"

        sheet2.update(
            values,
            range_name=range_name,
            value_input_option="USER_ENTERED"
        )

    status["sheet_update"] = "OK"

    print("[+] Sheet2 column C updated")

except Exception as e:

    status["sheet_update"] = f"Failed: {e}"

    status["errors"].append(
        f"Sheet update: {e}"
    )

    print(f"Sheet update failed: {e}")


# ============================================================
# SAVE TV.M3U
# ============================================================

try:

    os.makedirs(
        os.path.dirname(
            os.path.abspath(LOCAL_FILE_PATH)
        ),
        exist_ok=True
    )

    with open(
        LOCAL_FILE_PATH,
        "w",
        encoding="utf-8"
    ) as f:

        f.write("#EXTM3U\n")

        for name, link in zip(
            col_a,
            col_c_links
        ):

            f.write(f"{name}\n")
            f.write(f"{link}\n")

    status["m3u_save"] = "OK"

    print("[+] tv.m3u saved locally")

except Exception as e:

    status["m3u_save"] = f"Failed: {e}"

    status["errors"].append(
        f"M3U save: {e}"
    )

    print(f"M3U save failed: {e}")


# ============================================================
# GITHUB CONNECTION
# ============================================================

repo = None

if not GITHUB_TOKEN:

    msg = "GITHUB_TOKEN is missing"

    status["git_push"] = f"Failed: {msg}"

    status["errors"].append(msg)

    print(f"ERROR: {msg}")

else:

    try:

        g = Github(GITHUB_TOKEN)

        repo = g.get_repo(REPO_FULL_NAME)

        print(
            f"[+] Connected to GitHub: {REPO_FULL_NAME}"
        )

    except Exception as e:

        status["git_push"] = f"Failed: {e}"

        status["errors"].append(
            f"GitHub connection: {e}"
        )

        print(f"GitHub connection failed: {e}")


# ============================================================
# PUSH TV.M3U TO GITHUB
# ============================================================

if repo and status["m3u_save"] == "OK":

    print("[+] Pushing tv.m3u to GitHub")

    try:

        with open(
            LOCAL_FILE_PATH,
            "r",
            encoding="utf-8"
        ) as f:

            content = f.read()

        try:

            file = repo.get_contents(
                GIT_FILE_NAME,
                ref=BRANCH
            )

        except GithubException as e:

            if e.status != 404:
                raise

            repo.create_file(
                GIT_FILE_NAME,
                "Create IPTV tv.m3u",
                content,
                branch=BRANCH
            )

            git_status = "tv.m3u created"

        else:

            repo.update_file(
                GIT_FILE_NAME,
                "Update IPTV tv.m3u",
                content,
                file.sha,
                branch=BRANCH
            )

            git_status = "tv.m3u updated"

        status["git_push"] = git_status

        print(f"[+] GitHub: {git_status}")

    except Exception as e:

        status["git_push"] = f"Failed: {e}"

        status["errors"].append(
            f"Git push: {e}"
        )

        print(f"Git push failed: {e}")


# ============================================================
# BUILD EXECUTION SUMMARY
# ============================================================

run_time = get_timestamp()

duration = round(
    time.time() - status["start_time"],
    2
)

summary = (
    f"{run_time} - Execution completed. "
    f"API: {status['api']}, "
    f"Sheet: {status['sheet_update']}, "
    f"m3u: {status['m3u_save']}, "
    f"Git: {status['git_push']}"
)

if status["errors"]:

    summary += (
        f" | Errors: {len(status['errors'])}"
    )

summary += f" | Duration: {duration}s"


# ============================================================
# UPDATE GITHUB LOG — NEWEST FIRST
# ============================================================

if repo:

    try:

        new_log_line = summary + "\n"

        try:

            log_github_file = repo.get_contents(
                LOG_FILE_NAME,
                ref=BRANCH
            )

        except GithubException as e:

            if e.status != 404:
                raise

            # Create log if it does not exist
            repo.create_file(
                LOG_FILE_NAME,
                "Create Basnet runtime log",
                new_log_line,
                branch=BRANCH
            )

            status["log_update"] = "Created"

            print("[+] GitHub log created")

        else:

            # Read previous log
            old_content = (
                log_github_file.decoded_content
                .decode("utf-8")
            )

            # Keep only execution summary entries
            filtered_lines = [
                line
                for line in old_content.splitlines()
                if (
                    re.match(r'^\d{4}-\d{2}-\d{2}', line)
                    and "Execution completed" in line
                )
            ]

            # Add newest entry at the top
            new_content = (
                new_log_line
                + "\n".join(filtered_lines)
                + ("\n" if filtered_lines else "")
            )

            repo.update_file(
                LOG_FILE_NAME,
                "Update Basnet runtime log - newest first",
                new_content,
                log_github_file.sha,
                branch=BRANCH
            )

            status["log_update"] = "OK"

            print(
                "[+] GitHub log updated (newest first)"
            )

    except Exception as e:

        status["log_update"] = f"Failed: {e}"

        status["errors"].append(
            f"Log update: {e}"
        )

        print(f"GitHub log update failed: {e}")

else:

    status["log_update"] = "Skipped - GitHub unavailable"


# ============================================================
# FINAL SUMMARY
# ============================================================

print()
print("=" * 60)
print("BASNET IPTV AUTOMATION SUMMARY")
print("=" * 60)

print(f"API:          {status['api']}")
print(f"Sheet update: {status['sheet_update']}")
print(f"M3U save:     {status['m3u_save']}")
print(f"Git push:     {status['git_push']}")
print(f"Log update:   {status['log_update']}")
print(f"Duration:     {duration}s")

if status["errors"]:

    print()
    print(f"Total errors: {len(status['errors'])}")

    for error in status["errors"]:
        print(f" - {error}")

else:

    print()
    print("[+] No errors reported")

print("=" * 60)
print("[+] Script finished")