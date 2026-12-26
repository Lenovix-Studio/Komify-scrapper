from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx
import asyncio
import logging
import os
import re
import sys
from typing import Optional
from urllib.parse import urlparse
from dotenv import load_dotenv
from curl_cffi.requests import ProxySpec
from playwright.sync_api import ProxySettings
from extractors import extract_metadata, is_nhentai_metadata_page
from extractor_api import process_file_extraction

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("komify_scraper")

load_dotenv()

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:4001")
BACKEND_LOGS_URL = f"{BACKEND_URL}/system-logs"
NHENTAI_DOB = os.getenv("NHENTAI_DATE_OF_BIRTH", "2001-05-02")
NHENTAI_HEADLESS = os.getenv("NHENTAI_HEADLESS", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
NHENTAI_KEEP_BROWSER_OPEN = os.getenv(
    "NHENTAI_KEEP_BROWSER_OPEN", "false"
).strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# Proxy configuration & List with Country annotations
PROXY_LIST = [
    "http://ivjnubqy:6d13r4kefqsp@38.154.185.97:6370",  # United States (Piscataway) - terverifikasi lolos age gate
]


def get_proxy_dict(proxy_url: Optional[str]) -> Optional[ProxySpec]:
    """Return curl_cffi proxies dict or None."""
    if proxy_url:
        return {"http": proxy_url, "https": proxy_url}
    return None


def parse_dob(dob_str: str) -> tuple[str, str, str]:
    """Parse YYYY-MM-DD into (month_mm, day_dd, year_yyyy)."""
    match = re.match(r"^\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s*$", dob_str)
    if not match:
        match = re.match(r"^\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s*$", "2001-05-02")
    assert match is not None
    year, month, day = match.group(1), int(match.group(2)), int(match.group(3))
    return f"{month:02d}", f"{day:02d}", year


def build_playwright_proxy(proxy_url: Optional[str]) -> Optional[ProxySettings]:
    """Convert http://user:pass@host:port into Playwright proxy dict."""
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        return None
    proxy_cfg: ProxySettings = {
        "server": f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}"
    }
    if parsed.username:
        proxy_cfg["username"] = parsed.username
    if parsed.password:
        proxy_cfg["password"] = parsed.password
    return proxy_cfg


def fetch_nhentai_with_age_gate(
    url: str,
    proxy_url: Optional[str],
    headless: bool = NHENTAI_HEADLESS,
    keep_browser_open: bool = NHENTAI_KEEP_BROWSER_OPEN,
) -> str:
    """Open nhentai.net via Playwright, fill DOB from env, and click Yes."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    mm, dd, yyyy = parse_dob(NHENTAI_DOB)
    pw_proxy = build_playwright_proxy(proxy_url)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            slow_mo=0 if headless else 250,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = (
            browser.new_context(
                proxy=pw_proxy,
                viewport={"width": 1280, "height": 800},
            )
            if pw_proxy
            else browser.new_context(viewport={"width": 1280, "height": 800})
        )
        page = context.new_page()
        page.set_default_timeout(20000)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)

            age_form = page.locator("form.age-card")
            if age_form.count() > 0 and age_form.first.is_visible():
                month_input = page.locator("#age-month")
                day_input = page.locator("#age-day")
                year_input = page.locator("#age-year")

                for field, value in (
                    (month_input, mm),
                    (day_input, dd),
                    (year_input, yyyy),
                ):
                    field.click()
                    field.fill(value)
                    field.press("Escape")
                    field.dispatch_event("input")
                    field.dispatch_event("change")

                submit_btn = page.locator(
                    'form.age-card button[type="submit"].age-btn.primary'
                )
                if submit_btn.count() == 0:
                    submit_btn = page.locator("form.age-card").get_by_role(
                        "button", name="Yes, I'm 18 or older"
                    )
                submit_btn.click()

                age_form.first.wait_for(state="hidden", timeout=15000)
                page.wait_for_timeout(1500)
                logger.info("Age-gate nhentai tertutup; menunggu judul metadata dimuat")

            try:
                page.wait_for_function(
                    """() => {
                        const stillHasAgeCard = Array.from(
                            document.querySelectorAll("form.age-card")
                        ).some((el) => {
                            const style = window.getComputedStyle(el);
                            return style.display !== "none" && style.visibility !== "hidden";
                        });
                        if (stillHasAgeCard) return false;

                        return Array.from(document.querySelectorAll("h1")).some(
                            (heading) => {
                                const text = (heading.textContent || "").trim();
                                return (
                                    text.length > 0 &&
                                    text.toLowerCase() !== "are you 18 or older?" &&
                                    !heading.closest("form.age-card")
                                );
                            }
                        );
                    }""",
                    timeout=15000,
                )
            except PlaywrightTimeoutError as e:
                html = page.content()
                if (
                    "Just a moment..." in html
                    or "Enable JavaScript and cookies to continue" in html
                ):
                    raise RuntimeError("Masih tertahan di Cloudflare challenge") from e
                raise RuntimeError(
                    "Judul metadata nhentai tidak muncul setelah navigasi "
                    "atau konfirmasi umur."
                ) from e

            logger.info("Judul metadata nhentai tersedia; mengambil HTML")
            html = page.content()
            if (
                "Just a moment..." in html
                or "Enable JavaScript and cookies to continue" in html
            ):
                raise RuntimeError("Masih tertahan di Cloudflare challenge")
            if not is_nhentai_metadata_page(html):
                raise RuntimeError(
                    "Halaman metadata nhentai belum dimuat setelah age-gate."
                )

            return html
        finally:
            if keep_browser_open:
                input(
                    "Browser debug terbuka. Periksa halaman, lalu tekan ENTER untuk menutup..."
                )
            context.close()
            browser.close()


async def log_to_backend(
    level: str,
    message: str,
    stack_trace: Optional[str] = None,
    context: Optional[dict] = None,
):
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                BACKEND_LOGS_URL,
                json={
                    "level": level,
                    "source": "SCRAPER",
                    "message": message,
                    "stack_trace": stack_trace,
                    "context": context,
                },
            )
    except Exception as e:
        logger.error(f"Failed to send log to backend: {e}")


app = FastAPI(title="Komify Scraper Service")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ScrapeRequest(BaseModel):
    url: str
    debug_browser: bool = False
    keep_browser_open: bool = False
    no_proxy: bool = True


@app.post("/api/v1/scrape")
async def trigger_scrape(request: ScrapeRequest):
    logger.info(f"Scraping: {request.url}")
    if not request.url.startswith("http"):
        raise HTTPException(status_code=400, detail="Invalid URL")

    try:
        from curl_cffi import requests as c_requests

        cookies = {}
        if "e-hentai.org" in request.url:
            cookies["nw"] = "1"

        def fetch_page():
            if (
                "hitomi.la" in request.url
                or "doujindesu" in request.url
                or "doujin.desu" in request.url
            ):
                try:
                    if sys.platform == "win32":
                        asyncio.set_event_loop_policy(
                            asyncio.WindowsProactorEventLoopPolicy()
                        )

                    from playwright.sync_api import sync_playwright

                    with sync_playwright() as p:
                        browser = p.chromium.launch(headless=True)
                        page = browser.new_page()
                        page.goto(request.url)
                        page.wait_for_load_state("networkidle", timeout=15000)
                        html = page.content()
                        browser.close()

                    class MockResponse:
                        status_code = 200
                        text = html

                    return MockResponse()
                except Exception as e:
                    import traceback

                    print(f"PLAYWRIGHT ERROR: {traceback.format_exc()}")
                    raise HTTPException(
                        status_code=500, detail=f"Playwright failed: {repr(e)}"
                    )

            # --- LOGIKA ROTASI PROXY OTOMATIS (FALLBACK) ---
            last_exception = None
            proxy_candidates = [None] if request.no_proxy else PROXY_LIST

            for current_proxy in proxy_candidates:
                proxy_target = (
                    current_proxy.split("@")[-1]
                    if current_proxy
                    else "direct connection"
                )
                try:
                    logger.info(f"Mencoba fetch menggunakan: {proxy_target}")

                    if "nhentai.net" in request.url:
                        html = fetch_nhentai_with_age_gate(
                            request.url,
                            current_proxy,
                            headless=(
                                False if request.debug_browser else NHENTAI_HEADLESS
                            ),
                            keep_browser_open=(
                                request.keep_browser_open or NHENTAI_KEEP_BROWSER_OPEN
                            ),
                        )

                        class PlaywrightResponse:
                            status_code = 200
                            text = html

                        logger.info(f"Berhasil terhubung via: {proxy_target}")
                        return PlaywrightResponse()

                    response = c_requests.get(
                        request.url,
                        cookies=cookies,
                        timeout=15.0,
                        impersonate="chrome",
                        proxies=get_proxy_dict(current_proxy),
                    )

                    if response.status_code == 200:
                        logger.info(f"Berhasil terhubung via: {proxy_target}")
                        return response

                    if "nhentai.net" in request.url and response.status_code == 429:
                        for mirror in ["nhentai.xxx", "nhentai.to", "nhentai.com"]:
                            mirror_url = request.url.replace("nhentai.net", mirror)
                            m_response = c_requests.get(
                                mirror_url,
                                cookies=cookies,
                                timeout=15.0,
                                impersonate="chrome",
                                proxies=get_proxy_dict(current_proxy),
                            )
                            if m_response.status_code == 200:
                                return m_response

                    logger.warning(
                        f"{proxy_target} merespons dengan status {response.status_code}, mencoba koneksi berikutnya..."
                    )
                except Exception as e:
                    last_exception = e
                    logger.warning(
                        f"{proxy_target} gagal/timeout: {str(e)}. Beralih ke koneksi berikutnya..."
                    )
                    continue

            raise HTTPException(
                status_code=500,
                detail=(
                    "Semua koneksi gagal terhubung."
                    if request.no_proxy
                    else "Semua proxy gagal terhubung."
                )
                + f" Error terakhir: {str(last_exception)}",
            )

        response = await asyncio.to_thread(fetch_page)

        if response.status_code != 200:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to fetch page. Status: {response.status_code}",
            )

        metadata = extract_metadata(request.url, response.text)

        return {"success": True, "data": metadata}

    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Scrape failed: {str(e)}")
        import traceback

        asyncio.create_task(
            log_to_backend(
                "ERROR",
                str(e),
                traceback.format_exc(),
                {
                    "url": request.url,
                },
            )
        )
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/v1/extract")
async def extract_file(file: UploadFile = File(...)):
    logger.info(f"Extracting file: {file.filename}")
    return await process_file_extraction(file)
