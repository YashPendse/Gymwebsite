import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import requests
import yaml
from dotenv import load_dotenv
from psycopg.conninfo import make_conninfo
from requests.adapters import HTTPAdapter 
from urllib3.util.retry import Retry
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DELTA_FILE_PATTERN = re.compile(r"^openfoodfacts_products_(\d+)_(\d+)\.json\.gz$")
log = logging.getLogger("pipeline")

@dataclass(frozen=True)
class Settings:
    index_url: str
    base_url: str
    user_agent: str
    backfill_files: int
    http: dict
    completeness_target_pct: float
    raw_dir: Path
    log_dir: Path
    database_url: str

def load_settings()->Settings:

    load_dotenv(PROJECT_ROOT / ".env")
    config = yaml.safe_load(Path(os.environ.get("PIPELTNE_CONFIG", PROJECT_ROOT / "config.yaml")).read_text())
    missing = [name for name in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD") if not os.environ.get(name)]
    if missing:
     raise RuntimeError(f"Missing environment variables {missing}(copy .env.example to .env)")
    return Settings(
        index_url=config["source"]["index_url"],
        base_url=config["source"]["base_url"].rstrip("/"),
        user_agent=os.environ.get("OFF_USER_AGENT") or config["source"]["user_agent"], 
        backfill_files=config["source"]["backfill_files"], 
        http=config["http"],
        completeness_target_pct=config ["metrics"]["completeness_target_pct"], 
        raw_dir=PROJECT_ROOT / config["paths"]["raw_dir"], 
        log_dir=PROJECT_ROOT / config["paths"]["log_dir"],
        database_url=make_conninfo(

            host=os.environ ["POSTGRES_HOST"],
            port=os.environ ["POSTGRES_PORT"],
            dbname=os.environ ["POSTGRES_DB"],
            user=os.environ["POSTGRES_USER"], 
            password=os.environ["POSTGRES_PASSWORD"], 
            options="-c timezone=UTC", 
        )
    )


def setup_logging(log_dir: Path, run_id: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(f"%(asctime)s %(levelname)s run ={run_id} %(message)s")
    formatter.converter=time.gmtime
    handlers = [logging.StreamHandler(sys.stdout), logging.FileHandler(log_dir / "pipeline.log")] 
    for handler in handlers:
      handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers)

def connect_to_database(database_url: str, attempts: int = 15) -> psycopg.Connection:
   for attempt in range(1, attempts +1):
        try:
         return psycopg.connect(database_url, autocommit=True, connect_timeout=5)
        except psycopg.OperationalError:
         if attempt == attempts:
          raise
        log.info("database not ready (attempt %d/%d), retrying...", attempt, attempts)
        time.sleep(2)

def create_http_session(settings: Settings) ->requests.Session:
        retry_policy= Retry(
        total=settings.http["max_retries"],
        backoff_factor=settings.http["backoff_factor"],
        status_forcelist=(429, 500, 502,503, 504), 
        allowed_methods=("GET",),
        respect_retry_after_header=True,
        )
        session=requests.Session()
        session.mount("https://",HTTPAdapter(max_retries=retry_policy))
        session.headers.update({"User-Agent":settings.user_agent})
        return session

def http_timeout(settings: Settings) -> tuple[float, float]:
 return settings.http["timeout_connect_seconds"], settings.http["timeout_read_seconds"]

def as_text(value)-> str | None:
    text=str(value).strip() if value is not None else ""
    return text or None

def parse_delta_index(index_text: str) -> list[tuple[str, int, int]]:
    files=[]
    for line in index_text.splitlines():
     match = DELTA_FILE_PATTERN.match(line.strip())
     if match:
      files.append((line.strip(), int(match[1]),int(match[2])))
    return sorted(files, key=lambda file: file[2])

def select_new_files(files: list[tuple[str,int,int]],watermark:datetime | None ,backfill_files:int,end_limit: datetime | None = None ) -> list[tuple[str,int,int]]:
    if end_limit is not None:
     files=[file for file in files if file[2]<=end_limit.timestamp()]
    if watermark is None:
     return files[-backfill_files:]  if backfill_files>0 else []
    return [file for file in files if file[2] if file[2]>watermark.timestamp()]

def new_watermark (current:datetime | None,file_end:int)->datetime:
 loaded=datetime.fromtimestamp(file_end,tz=timezone.utc)
 return loaded if current is None or loaded>current else current


      
def as_list(value) -> list[str]:
 text= [str(item) for item in value if item] if isinstance(value, list) else []
 return text or None

 

def parse_product(record: dict, source_file: str) -> dict | None:
    code= as_text(record.get("code"))
    modified= record.get("last_modified_t")
    if not code or not isinstance(modified, int):
      return None
    created = record.get("created_t")
    return{
    "code":code,
    "last_modified_t": modified, 
    "created_t": created if isinstance(created, int) else None, 
    "product_name": as_text(record.get("product_name")), 
    "brands": as_text(record.get("brands")), 
    "categories_tags": as_list(record.get("categories_tags")), 
    "countries_tags": as_list(record.get("countries_tags")), 
    "nutriscore_grade": as_text(record.get("nutriscore_grade")),
    "quantity": as_text(record.get("quantity")), 
    "source_file": source_file, 
    }