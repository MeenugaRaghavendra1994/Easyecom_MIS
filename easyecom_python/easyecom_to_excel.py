"""
EasyEcom MINI_SALES_REPORT -> BigQuery automation

Flow:
1. POST /getApiToken
2. POST /reports/queue
3. GET /reports/download?reportId=...
4. Download ZIP (or ZIP URL returned as JSON)
5. Extract CSV/XLSX files and replace the BigQuery table with filtered data

Install:
    pip install -r requirements.txt

Configure credentials in environment variables or .env:
    EASYECOM_API_KEY
    EASYECOM_EMAIL
    EASYECOM_PASSWORD
    BIGQUERY_SERVICE_ACCOUNT_FILE

The service account needs the BigQuery Data Editor role on the dataset.

Run:
    python easyecom_to_excel.py
"""

import base64
import io
import json
import logging
import os
import re
import sys
import time
import zipfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from dotenv import load_dotenv
from google.api_core.exceptions import NotFound
from google.cloud import bigquery
from google.oauth2 import service_account


# ------------------------- CONFIGURATION -------------------------

load_dotenv()

API_TOKEN_URL = "https://api.easyecom.io/getApiToken"
REPORT_QUEUE_URL = "https://api.easyecom.io/reports/queue"
REPORT_DOWNLOAD_URL = "https://api.easyecom.io/reports/download"

REPORT_TYPE = "MINI_SALES_REPORT"
INVOICE_TYPE = "ALL"
WAREHOUSE_IDS = "ix82194596416"
DATE_TYPE = "ORDER_DATE"
START_DATE = "2026-10-01"
END_DATE = date.today().isoformat()

BIGQUERY_PROJECT_ID = os.getenv("BIGQUERY_PROJECT_ID", "easyecom-mis-54633")
BIGQUERY_DATASET_ID = os.getenv("BIGQUERY_DATASET_ID", "Easyecom_orders")
BIGQUERY_TABLE_ID = os.getenv("BIGQUERY_TABLE_ID", "easyecom_orders")
BIGQUERY_LOCATION = os.getenv("BIGQUERY_LOCATION", "asia-south1")
BIGQUERY_SERVICE_ACCOUNT_FILE = os.getenv(
    "BIGQUERY_SERVICE_ACCOUNT_FILE", "bigquery_service_account.json"
)
PENDING_REPORT_ID_FILE = Path("easyecom_pending_report_id.txt")
JWT_CACHE_FILE = Path("easyecom_jwt_token.json")
JWT_VALIDITY_SECONDS = 90 * 24 * 60 * 60
JWT_REFRESH_BUFFER_SECONDS = 5 * 60
SYNC_STATE_TABLE_ID = (
    f"{BIGQUERY_PROJECT_ID}.{BIGQUERY_DATASET_ID}.easyecom_sync_state"
)

MAX_DOWNLOAD_ATTEMPTS = 60
RETRY_SECONDS = 3
MAX_RETRY_SECONDS = 20
REQUEST_TIMEOUT = 90

# Optional: set a custom User-Agent if your successful Postman request uses one.
# Do not use this to bypass CAPTCHA/WAF. If WAF blocks Python, ask EasyEcom
# to allow the integration's server-to-server traffic.
USER_AGENT = os.getenv("EASYECOM_USER_AGENT", "EasyEcom-Report-Integration/1.0")


# ------------------------- LOGGING -------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("easyecom_execution.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("easyecom")


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Missing {name}. Add it to your .env file or environment variables."
        )
    return value


def response_excerpt(response: requests.Response, limit: int = 1500) -> str:
    """Return a safe response excerpt for logs; never log credentials or JWT."""
    content_type = response.headers.get("Content-Type", "")
    if "json" in content_type.lower():
        try:
            body = response.json()
            # Avoid accidentally logging token values returned by API-1.
            if isinstance(body, dict) and isinstance(body.get("data"), dict):
                body["data"].pop("jwt_token", None)
                body["data"].pop("api_token", None)
            return json.dumps(body, ensure_ascii=False)[:limit]
        except ValueError:
            pass
    return response.text[:limit]


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
    )
    return session


def get_jwt_token(session: requests.Session, api_key: str,
                  email: str, password: str) -> str:
    log.info("STEP 1: Requesting EasyEcom JWT token")
    response = session.post(
        API_TOKEN_URL,
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        json={"email": email, "password": password},
        timeout=REQUEST_TIMEOUT,
    )
    log.info("API-1 HTTP status: %s", response.status_code)

    response.raise_for_status()
    data = response.json()
    token = (data.get("data") or {}).get("jwt_token")
    if not token:
        raise RuntimeError(
            "API-1 returned HTTP success, but data.jwt_token was not found. "
            "Check the API-1 response structure."
        )
    log.info("JWT received. Token length: %s (token value not logged)", len(token))
    return token


def get_jwt_expiry(token: str):
    """Read the exp claim from a JWT. Return None if it has no exp claim."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        exp = float(claims["exp"])
        return exp if exp > 0 else None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None

def save_jwt_cache(token: str) -> None:
    expires_at = get_jwt_expiry(token)
    if expires_at is None:
        expires_at = time.time() + JWT_VALIDITY_SECONDS
    cache_data = {
        "token": token,
        "expires_at": expires_at,
    }
    try:
        JWT_CACHE_FILE.write_text(json.dumps(cache_data), encoding="utf-8")
    except OSError:
        log.warning("Could not save JWT cache; a new token will be requested next run")
    save_jwt_to_bigquery(token, expires_at)


def log_jwt_expiry(token: str) -> None:
    expires_at = get_jwt_expiry(token)
    if expires_at is None:
        log.info("JWT has no exp claim")
        return
    ist = datetime.fromtimestamp(expires_at, ZoneInfo("Asia/Kolkata"))
    log.info("JWT expires at %s IST", ist.strftime("%Y-%m-%d %H:%M:%S"))
    if expires_at <= time.time():
        log.warning(
            "EasyEcom returned a JWT that is already expired. "
            "The script will not call the token API again in this run."
        )


def request_new_jwt_token(session: requests.Session, api_key: str,
                          email: str, password: str) -> str:
    token = get_jwt_token(session, api_key, email, password)
    expires_at = get_jwt_expiry(token)
    log_jwt_expiry(token)
    if expires_at is not None and expires_at <= time.time():
        log.warning(
            "The new JWT is already expired; the saved valid token is not replaced"
        )
        return token
    save_jwt_cache(token)
    return token


def get_saved_jwt_token(session: requests.Session, api_key: str,
                        email: str, password: str):
    """Return (token, requested_now). Read the token saved in BigQuery first."""
    bq_token, bq_expires_at = load_jwt_from_bigquery()
    try:
        cached_data = json.loads(JWT_CACHE_FILE.read_text(encoding="utf-8"))
        file_token = cached_data.get("token")
        file_expires_at = float(cached_data.get("expires_at", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        file_token = None
        file_expires_at = 0

    sources = (
        ("BigQuery", bq_token, bq_expires_at),
        ("local cache", file_token, file_expires_at),
    )
    for source, token, expires_at in sources:
        if not isinstance(token, str) or not token:
            continue
        token_exp = get_jwt_expiry(token)
        if token_exp is not None:
            expires_at = min(expires_at, token_exp)
        if expires_at > time.time() + JWT_REFRESH_BUFFER_SECONDS:
            log.info("Reusing saved JWT token from %s", source)
            log_jwt_expiry(token)
            if source != "BigQuery":
                # Keep BigQuery in sync so GitHub Actions uses this valid token.
                bq_exp = get_jwt_expiry(bq_token) if bq_token else None
                if bq_exp is None:
                    bq_exp = bq_expires_at
                bq_valid = bq_exp > time.time() + JWT_REFRESH_BUFFER_SECONDS
                if not bq_valid or bq_token != token:
                    save_jwt_to_bigquery(token, expires_at)
                    log.info("Saved the valid JWT token from %s to BigQuery", source)
            return token, False

    log.info("No valid saved JWT token found; requesting one new token")
    return request_new_jwt_token(session, api_key, email, password), True


class JwtTokenProvider:
    """Keep the current JWT. Call the token API at most once per script run."""

    def __init__(self, session: requests.Session, api_key: str,
                 email: str, password: str):
        self.session = session
        self.api_key = api_key
        self.email = email
        self.password = password
        self.token, self.requested = get_saved_jwt_token(
            session, api_key, email, password
        )

    def refresh(self) -> str:
        if self.requested:
            raise RuntimeError(
                "JWT token was already requested once in this run. "
                "The script stops here to avoid an EasyEcom block on the token API."
            )
        log.info("Requesting a new JWT token because EasyEcom rejected the cached one")
        self.token = request_new_jwt_token(
            self.session, self.api_key, self.email, self.password
        )
        self.requested = True
        return self.token


def generate_report(session: requests.Session, api_key: str,
                    tokens: JwtTokenProvider) -> dict:
    log.info("STEP 2: Queueing MINI_SALES_REPORT")
    payload = {
        "reportType": REPORT_TYPE,
        "params": {
            "invoiceType": INVOICE_TYPE,
            "warehouseIds": WAREHOUSE_IDS,
            "dateType": DATE_TYPE,
            "startDate": START_DATE,
            "endDate": END_DATE,
        },
    }
    retry_delays = (RETRY_SECONDS, 10)
    response = None
    for attempt in range(1, len(retry_delays) + 2):
        headers = {
            "x-api-key": api_key,
            "Authorization": f"Bearer {tokens.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        log.info("API-2 request URL: %s", REPORT_QUEUE_URL)
        log.info("API-2 request payload: %s", json.dumps(payload))
        log.info("API-2 Authorization: Bearer JWT returned by API-1 (attempt %s)", attempt)
        response = session.post(
            REPORT_QUEUE_URL,
            headers=headers,
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        log.info("API-2 HTTP status: %s", response.status_code)
        log.info("API-2 response: %s", response_excerpt(response))

        if response.status_code == 401:
            if tokens.requested:
                # Do not call the token API again in one run; EasyEcom can block it.
                raise RuntimeError(
                    "EasyEcom rejected the fresh JWT token (HTTP 401: "
                    f"{response_excerpt(response, 300)}). The token API was "
                    "already called once in this run, so the script stops. "
                    "Run the script again after some time."
                )
            if attempt <= len(retry_delays):
                log.warning("API-2 rejected the cached JWT token (HTTP 401); getting one new token")
                time.sleep(retry_delays[attempt - 1])
                tokens.refresh()
                continue
        break

    if response.status_code == 405 and (
        "human verification" in response.text.lower()
        or "awswaf" in response.text.lower()
    ):
        raise RuntimeError(
            "API-2 was blocked by AWS WAF CAPTCHA (HTTP 405). "
            "This is not a normal JWT error. Since the request works in Postman, "
            "compare Postman's generated cURL with this Python request. "
            "If Python is also challenged, ask EasyEcom to permit server-to-server "
            "requests from this machine/network. Do not attempt to bypass CAPTCHA."
        )

    response.raise_for_status()
    return response.json()


def find_value_recursive(obj, accepted_keys):
    if isinstance(obj, dict):
        for key in accepted_keys:
            value = obj.get(key)
            if value not in (None, ""):
                return value
        for value in obj.values():
            found = find_value_recursive(value, accepted_keys)
            if found not in (None, ""):
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = find_value_recursive(item, accepted_keys)
            if found not in (None, ""):
                return found
    return None


def get_report_id(report_response: dict) -> str:
    report_id = find_value_recursive(
        report_response, {"reportId", "report_id", "reportID"}
    )
    if report_id is None:
        raise RuntimeError(
            "Could not find reportId/report_id in API-2 response. "
            "Inspect the API-2 response logged above and update get_report_id()."
        )
    log.info("Report ID received: %s", report_id)
    return str(report_id)


def get_or_queue_report_id(session: requests.Session, api_key: str,
                           tokens: JwtTokenProvider) -> str:
    if PENDING_REPORT_ID_FILE.is_file():
        report_id = PENDING_REPORT_ID_FILE.read_text(encoding="utf-8").strip()
        if report_id:
            log.info("Resuming existing report ID: %s", report_id)
            return report_id

    report_response = generate_report(session, api_key, tokens)
    report_id = get_report_id(report_response)
    PENDING_REPORT_ID_FILE.write_text(report_id, encoding="utf-8")
    return report_id


def find_download_url(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if (
                isinstance(value, str)
                and value.lower().startswith(("https://", "http://"))
                and any(word in key.lower() for word in ("url", "download", "file", "link"))
            ):
                return value
        for value in obj.values():
            found = find_download_url(value)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = find_download_url(item)
            if found:
                return found
    return None


def is_zip_bytes(content: bytes) -> bool:
    return len(content) >= 4 and content[:2] == b"PK"


def download_zip(session: requests.Session, api_key: str,
                 tokens: JwtTokenProvider, report_id: str) -> bytes:
    log.info("STEP 3: Downloading report ID %s", report_id)
    url = f"{REPORT_DOWNLOAD_URL}?reportId={report_id}"

    wait_seconds = RETRY_SECONDS
    token_refreshes = 0
    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        headers = {
            "x-api-key": api_key,
            "Authorization": f"Bearer {tokens.token}",
            "Accept": "*/*",
        }
        log.info("API-3 download attempt %s/%s", attempt, MAX_DOWNLOAD_ATTEMPTS)
        response = session.get(
            url,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
        log.info("API-3 HTTP status: %s", response.status_code)
        log.info("API-3 Content-Type: %s", response.headers.get("Content-Type", ""))
        if response.status_code == 401 and not tokens.requested:
            log.warning("API-3 rejected the cached JWT token (HTTP 401); getting one new token")
            token_refreshes += 1
            tokens.refresh()
            continue
        response.raise_for_status()

        if is_zip_bytes(response.content):
            log.info("API-3 returned ZIP bytes (%s bytes)", len(response.content))
            return response.content

        if "text/html" in response.headers.get("Content-Type", "").lower():
            raise RuntimeError(
                "API-3 returned an HTML page instead of report data. Verify the "
                "download endpoint and authentication with EasyEcom."
            )

        # API-3 may instead return JSON containing a signed ZIP URL.
        try:
            body = response.json()
        except ValueError:
            body = None

        if isinstance(body, (dict, list)):
            download_url = find_download_url(body)
            data = body.get("data", {}) if isinstance(body, dict) else {}
            report_status = data.get("reportStatus", "unknown") if isinstance(data, dict) else "unknown"
            log.info(
                "API-3 report status: %s | download URL present: %s",
                report_status, bool(download_url),
            )
            if download_url:
                log.info("ZIP download URL found in API-3 response")
                # Signed object-storage URLs commonly do not require EasyEcom headers.
                file_response = session.get(
                    download_url,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=True,
                )
                log.info("ZIP URL HTTP status: %s", file_response.status_code)
                file_response.raise_for_status()
                if not is_zip_bytes(file_response.content):
                    raise RuntimeError(
                        "The download URL responded successfully, but the content "
                        "does not appear to be a ZIP file."
                    )
                log.info("ZIP downloaded (%s bytes)", len(file_response.content))
                return file_response.content

        # Non-ZIP response may mean report is still processing.
        log.warning(
            "Report is not ready or response is not ZIP (HTTP %s, Content-Type: %s)",
            response.status_code, response.headers.get("Content-Type", ""),
        )
        if attempt < MAX_DOWNLOAD_ATTEMPTS:
            log.info("Waiting %s seconds before next attempt", wait_seconds)
            time.sleep(wait_seconds)
            wait_seconds = min(wait_seconds * 2, MAX_RETRY_SECONDS)

    raise TimeoutError(
        "Report did not become downloadable after "
        f"{MAX_DOWNLOAD_ATTEMPTS} attempts."
    )


def read_zip_tables(zip_bytes: bytes) -> pd.DataFrame:
    log.info("STEP 4: Extracting report ZIP in memory")
    frames = []

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            names = archive.namelist()
            log.info("ZIP contains %s entries: %s", len(names), names)

            for name in names:
                if name.endswith("/") or name.startswith("__MACOSX/"):
                    continue

                suffix = Path(name).suffix.lower()
                raw = archive.read(name)

                if suffix == ".csv":
                    log.info("Reading CSV: %s (%s bytes)", name, len(raw))
                    parsed = None
                    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin1"):
                        try:
                            parsed = pd.read_csv(
                                io.BytesIO(raw), dtype=str, encoding=encoding,
                                keep_default_na=False
                            )
                            break
                        except UnicodeDecodeError:
                            continue
                    if parsed is None:
                        raise RuntimeError(f"Could not decode CSV file: {name}")
                    frames.append(parsed)

                elif suffix in (".xlsx", ".xls"):
                    log.info("Reading Excel file inside ZIP: %s", name)
                    frames.append(
                        pd.read_excel(io.BytesIO(raw), dtype=str).fillna("")
                    )
                else:
                    log.info("Skipping unsupported ZIP entry: %s", name)

    except zipfile.BadZipFile as exc:
        raise RuntimeError("API-3 download is not a valid ZIP archive.") from exc

    if not frames:
        raise RuntimeError(
            "ZIP was extracted, but no CSV/XLSX files were found inside it."
        )

    # Combine multiple files with the same report columns.
    combined = pd.concat(frames, ignore_index=True, sort=False).fillna("")
    log.info("Combined report rows: %s | columns: %s",
             len(combined), len(combined.columns))
    return combined


def sanitize_column_name(name, used_names: set) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_]", "_", str(name).strip())
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"col_{cleaned}"
    base = cleaned
    suffix = 2
    while cleaned in used_names:
        cleaned = f"{base}_{suffix}"
        suffix += 1
    used_names.add(cleaned)
    return cleaned


def get_bigquery_client() -> bigquery.Client:
    credentials_path = Path(BIGQUERY_SERVICE_ACCOUNT_FILE).expanduser()
    if not credentials_path.is_absolute():
        credentials_path = Path(__file__).resolve().parent / credentials_path
    if not credentials_path.is_file():
        raise RuntimeError(
            "BigQuery service-account JSON file not found: "
            f"{credentials_path}. Set BIGQUERY_SERVICE_ACCOUNT_FILE."
        )
    credentials = service_account.Credentials.from_service_account_file(
        str(credentials_path)
    )
    return bigquery.Client(
        project=BIGQUERY_PROJECT_ID,
        credentials=credentials,
        location=BIGQUERY_LOCATION,
    )


def load_jwt_from_bigquery():
    """Return (token, expires_at) saved in BigQuery, or (None, 0)."""
    try:
        client = get_bigquery_client()
        query = (
            f"SELECT jwt_token, expires_at FROM `{SYNC_STATE_TABLE_ID}` "
            "ORDER BY updated_at DESC LIMIT 1"
        )
        rows = list(client.query(query, location=BIGQUERY_LOCATION).result())
    except Exception as exc:
        log.info("Could not read JWT token from BigQuery: %s", type(exc).__name__)
        return None, 0
    if not rows:
        return None, 0
    row = rows[0]
    token = row.get("jwt_token") or ""
    try:
        expires_at = float(row.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if not token:
        return None, 0
    return token, expires_at


def save_jwt_to_bigquery(token: str, expires_at: float) -> None:
    """Save the JWT token in the BigQuery state table (one row, replaced)."""
    schema = [
        bigquery.SchemaField("jwt_token", "STRING"),
        bigquery.SchemaField("expires_at", "STRING"),
        bigquery.SchemaField("updated_at", "STRING"),
    ]
    row = {
        "jwt_token": token,
        "expires_at": str(expires_at),
        "updated_at": datetime.now(ZoneInfo("Asia/Kolkata")).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
    }
    try:
        client = get_bigquery_client()
        try:
            client.get_table(SYNC_STATE_TABLE_ID)
        except NotFound:
            log.info("Creating BigQuery state table %s", SYNC_STATE_TABLE_ID)
            client.create_table(bigquery.Table(SYNC_STATE_TABLE_ID, schema=schema))
        job_config = bigquery.LoadJobConfig(
            schema=schema,
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
        job = client.load_table_from_json(
            [row], SYNC_STATE_TABLE_ID, job_config=job_config,
            location=BIGQUERY_LOCATION,
        )
        job.result()
        log.info("JWT token saved in BigQuery table %s", SYNC_STATE_TABLE_ID)
    except Exception as exc:
        log.warning(
            "Could not save JWT token in BigQuery: %s", type(exc).__name__
        )


def save_to_bigquery(df: pd.DataFrame):
    selected_column_indexes = [4, 6, 10, 11, 13, 20, 22, 26, 27, 28, 31, 32, 36, 37]
    if df.shape[1] <= max(selected_column_indexes):
        raise RuntimeError(
            "EasyEcom report has fewer than 38 columns; cannot apply the "
            "configured BigQuery columns and filters."
        )

    clean_df = df.copy()
    for column_index in selected_column_indexes:
        clean_df.iloc[:, column_index] = (
            clean_df.iloc[:, column_index]
            .fillna("")
            .astype(str)
            .str.replace("`", "", regex=False)
        )

    channel = clean_df.iloc[:, 6].str.strip()
    status = clean_df.iloc[:, 10].str.strip()
    accepted_statuses = {"Shipped", "Assigned", "Confirmed", "Pending"}
    filtered_df = clean_df.loc[
        channel.eq("B2C") & status.isin(accepted_statuses)
    ].iloc[:, selected_column_indexes].copy()
    filtered_df["Updated AT"] = datetime.now(ZoneInfo("Asia/Kolkata")).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    used_names = set()
    headers = [
        sanitize_column_name(column, used_names)
        for column in filtered_df.columns
    ]
    filtered_df.columns = headers
    rows = filtered_df.fillna("").astype(str).to_dict(orient="records")

    table_id = f"{BIGQUERY_PROJECT_ID}.{BIGQUERY_DATASET_ID}.{BIGQUERY_TABLE_ID}"
    schema = [bigquery.SchemaField(name, "STRING") for name in headers]

    log.info("STEP 5: Replacing BigQuery table %s", table_id)
    log.info(
        "Filtered report rows: %s -> %s; selected columns: %s",
        len(df), len(rows), len(headers),
    )

    client = get_bigquery_client()

    try:
        client.get_table(table_id)
    except NotFound:
        log.info("Table %s does not exist; creating it", table_id)
        # Tables take the dataset location; no location argument is needed.
        client.create_table(bigquery.Table(table_id, schema=schema))

    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
    )
    if rows:
        job = client.load_table_from_json(
            rows, table_id, job_config=job_config, location=BIGQUERY_LOCATION
        )
    else:
        # An empty load job replaces the table with zero rows.
        # It does not use TRUNCATE, because that needs billing.
        log.warning("No rows after filter; replacing table with zero rows")
        job = client.load_table_from_file(
            io.BytesIO(b""), table_id, job_config=job_config,
            location=BIGQUERY_LOCATION,
        )
    job.result()

    log.info(
        "BigQuery table replaced. Rows: %s | Columns: %s | Table: %s",
        len(rows), len(headers), table_id,
    )


def main():
    started = time.time()
    log.info("=" * 65)
    log.info("EASYECOM AUTOMATION STARTED")
    log.info("Date range: %s to %s", START_DATE, END_DATE)
    log.info("Warehouse IDs: %s", WAREHOUSE_IDS)
    log.info("=" * 65)

    api_key = required_env("EASYECOM_API_KEY")
    email = required_env("EASYECOM_EMAIL")
    password = required_env("EASYECOM_PASSWORD")

    session = make_session()
    tokens = JwtTokenProvider(session, api_key, email, password)
    resumed = (
        PENDING_REPORT_ID_FILE.is_file()
        and bool(PENDING_REPORT_ID_FILE.read_text(encoding="utf-8").strip())
    )
    report_id = get_or_queue_report_id(session, api_key, tokens)
    try:
        zip_bytes = download_zip(session, api_key, tokens, report_id)
    except requests.HTTPError as exc:
        # A saved report ID can expire on the EasyEcom side. If the API
        # rejects that ID (4xx), drop it and queue one new report.
        status = exc.response.status_code if exc.response is not None else None
        if not resumed or status is None or not (400 <= status < 500):
            raise
        log.warning(
            "Saved report ID %s was rejected (HTTP %s); queueing a new report",
            report_id, status,
        )
        PENDING_REPORT_ID_FILE.unlink(missing_ok=True)
        report_id = get_or_queue_report_id(session, api_key, tokens)
        zip_bytes = download_zip(session, api_key, tokens, report_id)
    report_df = read_zip_tables(zip_bytes)
    save_to_bigquery(report_df)
    PENDING_REPORT_ID_FILE.unlink(missing_ok=True)

    log.info("=" * 65)
    log.info("AUTOMATION COMPLETED in %.1f seconds", time.time() - started)
    log.info("=" * 65)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("AUTOMATION FAILED")
        raise
