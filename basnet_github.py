import os
import re
import requests
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from github import Github
from datetime import datetime, timedelta, timezone
import sys
import time
from urllib.parse import urlparse

# --- CONFIG ---
BASE_DIR = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
LOCAL_FILE_PATH = os.path.join(BASE_DIR, "tv.m3u")
LOG_FILE_LOCAL = os.path.join(BASE_DIR, "PyToGit_log.txt")
CREDS_FILE = os.environ.get("GOOGLE_CREDENTIALS_FILE", "credentials.json")

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO_FULL_NAME = os.environ.get("GITHUB_REPOSITORY", "Iptvpl/Fetch")
BRANCH = "main"
GIT_FILE_NAME = "tv.m3u"
LOG_FILE_NAME = "log.txt"
SOCKS_URL = os.environ.get("SOCKS_URL", "")

# --- Helper: timestamp with timezone +6 ---
def get_timestamp():
    tz = timezone(timedelta(hours=6))
    return datetime.now(tz).strftime('%Y-%m-%d %I:%M:%S %p')

# --- Logging helper: writes to local log file ---
def log_to_local(message):
    with open(LOG_FILE_LOCAL, "a", encoding="utf-8") as f:
        f.write(f"{get_timestamp()} - {message}\n")

# --- Status tracking ---
status = {
    "start_time": time.time(),
    "api": "Not attempted",
    "sheet_update": "Not attempted",
    "m3u_save": "Not attempted",
    "git_push": "Not attempted",
    "log_update": "Not attempted",
    "errors": []
}

log_to_local("Script started")

# --- Check credentials ---
if not os.path.exists(CREDS_FILE):
    log_to_local("❌ credentials.json not found")
    print("❌ Error: credentials.json not found")
    sys.exit(1)

# --- Google Sheets ---
scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
try:
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDS_FILE, scope)
    client = gspread.authorize(creds)
    spreadsheet = client.open("Basnet IPTV")
    sheet2 = spreadsheet.worksheet("Sheet2")
except Exception as e:
    msg = f"Google Sheets connection failed: {e}"
    log_to_local(f"❌ {msg}")
    status["errors"].append(msg)
    print(f"❌ {msg}")
    sys.exit(1)

# Read columns
col_a = sheet2.col_values(1)[1:]  # Names
col_b = sheet2.col_values(2)[1:]  # IDs (with spaces)

# --- Normalization function ---
def normalize_id(s):
    if not s:
        return ""
    s = re.sub(r'[._\-]', ' ', s)
    s = re.sub(r'\s+', ' ', s)
    return s.strip().upper()

# --- Fetch API ---
API_URL = "http://10.99.99.99/api/channels"
id_to_url = {}
try:
    request_proxies = {"http": SOCKS_URL, "https": SOCKS_URL} if SOCKS_URL else None
    response = requests.get(API_URL, timeout=10, proxies=request_proxies)
    response.raise_for_status()
    channels = response.json()
    for ch in channels:
        raw_id = ch.get("id")
        url = ch.get("url")
        if raw_id and url:
            norm = normalize_id(raw_id)
            if norm not in id_to_url:
                id_to_url[norm] = url
    status["api"] = f"OK - {len(channels)} channels, {len(id_to_url)} mapped"
    log_to_local(f"✅ API fetched: {status['api']}")
    print(f"✅ API fetched: {status['api']}")
except Exception as e:
    status["api"] = f"Failed: {e}"
    status["errors"].append(f"API: {e}")
    log_to_local(f"❌ API fetch failed: {e}")
    print(f"⚠️ API fetch failed: {e}")
    id_to_url = {}

# --- Match IDs and build links (blank if not found) ---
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
        unmatched.append((idx+2, raw_id, norm))

if unmatched:
    log_to_local(f"⚠️ {len(unmatched)} IDs unmatched (first 5 shown): " +
                 ", ".join([f"Row{r}: '{i}'" for r,i,_ in unmatched[:5]]))
    print(f"⚠️ {len(unmatched)} IDs unmatched (see log)")
else:
    log_to_local("✅ All IDs matched")
    print("✅ All IDs matched")

# --- Update Sheet2 column C ---
try:
    values = [[v] for v in col_c_links]
    range_name = f'C2:C{len(col_c_links)+1}'
    sheet2.update(values, range_name=range_name, value_input_option='USER_ENTERED')
    status["sheet_update"] = "OK"
    log_to_local("✅ Sheet2 column C updated")
    print("✅ Sheet2 column C updated")
except Exception as e:
    status["sheet_update"] = f"Failed: {e}"
    status["errors"].append(f"Sheet update: {e}")
    log_to_local(f"❌ Sheet update failed: {e}")
    print(f"❌ Sheet update failed: {e}")

# --- Save tv.m3u ---
os.makedirs(os.path.dirname(os.path.abspath(LOCAL_FILE_PATH)), exist_ok=True)
try:
    with open(LOCAL_FILE_PATH, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for name, link in zip(col_a, col_c_links):
            f.write(f"{name}\n")
            f.write(f"{link}\n")   # blank line if link empty
    status["m3u_save"] = "OK"
    log_to_local("✅ tv.m3u saved locally")
    print("✅ tv.m3u saved locally")
except Exception as e:
    status["m3u_save"] = f"Failed: {e}"
    status["errors"].append(f"m3u save: {e}")
    log_to_local(f"❌ Failed to save tv.m3u: {e}")
    print(f"❌ Failed to save tv.m3u: {e}")

# --- Push to GitHub ---
print("🚀 Pushing to GitHub...")
if not GITHUB_TOKEN:
    raise SystemExit("❌ GITHUB_TOKEN is missing. Check workflow permissions and env.")
g = Github(GITHUB_TOKEN)
repo = g.get_repo(REPO_FULL_NAME)
git_status = "Not attempted"
try:
    with open(LOCAL_FILE_PATH, "r", encoding="utf-8") as f:
        content = f.read()
    try:
        file = repo.get_contents(GIT_FILE_NAME, ref=BRANCH)
        repo.update_file(GIT_FILE_NAME, "Update IPTV tv.m3u", content, file.sha, branch=BRANCH)
        git_status = "Git push succeeded (tv.m3u updated)"
    except:
        repo.create_file(GIT_FILE_NAME, "Create IPTV tv.m3u", content, branch=BRANCH)
        git_status = "tv.m3u created (previously missing)"
    status["git_push"] = git_status
    log_to_local(f"✅ {git_status}")
    print(f"✅ {git_status}")
except Exception as e:
    git_status = f"Git push failed: {e}"
    status["git_push"] = git_status
    status["errors"].append(f"Git push: {e}")
    log_to_local(f"❌ {git_status}")
    print(f"❌ {git_status}")

# --- Update GitHub log (prepend, keep only summary lines, descending order) ---
try:
    tz = timezone(timedelta(hours=6))
    run_time = datetime.now(tz).strftime('%Y-%m-%d %I:%M:%S %p')
    # Build summary line
    summary = (f"{run_time} - Execution completed. "
               f"API: {status['api']}, Sheet: {status['sheet_update']}, "
               f"m3u: {status['m3u_save']}, Git: {status['git_push']}")
    if status["errors"]:
        summary += f" | Errors: {len(status['errors'])}"
    new_log_line = summary + "\n"

    # Read existing log content from GitHub
    try:
        log_github_file = repo.get_contents(LOG_FILE_NAME, ref=BRANCH)
        old_content = log_github_file.decoded_content.decode()
        # Keep only lines that look like summary entries (start with date and contain "Execution completed")
        lines = old_content.splitlines()
        # Filter: keep lines that have a timestamp pattern and contain "Execution completed"
        # We'll keep lines that match: 4 digits-2 digits-2 digits space and contain "Execution completed"
        filtered_lines = [line for line in lines if re.match(r'\d{4}-\d{2}-\d{2}', line) and "Execution completed" in line]
        # Prepend new line
        new_content = new_log_line + "\n".join(filtered_lines)
        # Ensure trailing newline
        if new_content and not new_content.endswith('\n'):
            new_content += '\n'
        repo.update_file(LOG_FILE_NAME, "Update log (prepend summary)", new_content, log_github_file.sha, branch=BRANCH)
        status["log_update"] = "OK (prepended, filtered old entries)"
        log_to_local("✅ GitHub log updated (prepended summary, removed old entries)")
    except Exception as e:
        # Create only when GitHub confirms the file is missing.
        if getattr(e, "status", None) == 404:
            repo.create_file(LOG_FILE_NAME, "Create log.txt", new_log_line, branch=BRANCH)
            status["log_update"] = "Created"
            log_to_local("✅ GitHub log created")
        else:
            raise
except Exception as e:
    status["log_update"] = f"Failed: {e}"
    status["errors"].append(f"Log update: {e}")
    log_to_local(f"❌ GitHub log update failed: {e}")

# --- Final local log entry with summary ---
final_summary = (f"Script finished. API: {status['api']}, "
                 f"Sheet: {status['sheet_update']}, m3u: {status['m3u_save']}, "
                 f"Git: {status['git_push']}, Log: {status['log_update']}")
if status["errors"]:
    final_summary += f" | {len(status['errors'])} error(s) occurred"
log_to_local(final_summary)

print("✅ Script finished.")
print(f"Summary: {final_summary}")