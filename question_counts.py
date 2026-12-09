"""Record completed MKSAP and AMBOSS question counts by date."""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError, async_playwright
except ModuleNotFoundError:  # pragma: no cover - used for local unit tests
    Page = Any  # type: ignore[assignment]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[misc, assignment]
    async_playwright = None  # type: ignore[assignment]

OUT = Path("question_counts.json")
META_OUT = Path("question_counts_metadata.json")
EASTERN = ZoneInfo("America/New_York")
SCHEDULE_UTC_TIMES = ((13, 30), (16, 30), (22, 30), (3, 30))


async def fill_first(page: Page, selectors: list[str], value: str) -> bool:
    for selector in selectors:
        locator = page.locator(selector).first
        if await locator.count() and await locator.is_visible():
            await locator.fill(value)
            return True
    return False


async def click_first(page: Page, pattern: re.Pattern[str]) -> bool:
    for role in ("button", "link"):
        locator = page.get_by_role(role, name=pattern).first
        if await locator.count() and await locator.is_visible():
            await locator.click(timeout=5_000)
            return True
    locator = page.get_by_text(pattern).first
    if await locator.count() and await locator.is_visible():
        await locator.click(timeout=5_000)
        return True
    return False


async def mksap_page_context(page: Page, response_status: int | None = None) -> str:
    controls = await page.locator("a, button, [role='button']").all_inner_texts()
    labels = [
        label.strip()
        for label in controls
        if label.strip() and re.search(r"question|bank|menu|nav|expand|study", label, re.I)
    ]
    top_left = await page.locator("button, [role='button']").evaluate_all(
        """elements => elements.map(element => {
            const rect = element.getBoundingClientRect();
            return {
                x: Math.round(rect.x),
                y: Math.round(rect.y),
                label: element.getAttribute('aria-label') || element.title || '',
                text: (element.innerText || '').trim(),
                className: String(element.className).slice(0, 80)
            };
        }).filter(item => item.x >= 0 && item.x < 160 && item.y >= 0 && item.y < 120)
          .slice(0, 10)"""
    )
    page_state = await page.evaluate(
        """() => ({
            readyState: document.readyState,
            bodyCharacters: document.body?.innerText?.trim().length || 0,
            controlCount: document.querySelectorAll('a, button, [role="button"]').length,
            iframeCount: document.querySelectorAll('iframe').length
        })"""
    )
    return (
        f"URL: {page.url.split('?')[0]}; response status: {response_status}; "
        f"matching controls: {labels[:20]}; "
        f"top-left controls: {top_left}; page state: {page_state}"
    )


def login_failure_reason(body: str, service_name: str) -> str | None:
    if re.search(r"captcha|robot|verification required|security check|challenge", body, re.I):
        return f"{service_name} requires an interactive verification step."
    if re.search(
        r"invalid credentials|invalid password|incorrect password|username or password is incorrect|your username or password is incorrect|login failed|authentication failed|wrong password|wrong email|account not found",
        body,
        re.I,
    ):
        return f"{service_name} rejected the submitted credentials."
    if re.search(r"two[- ]factor|mfa|multifactor|verify your identity|verification code", body, re.I):
        return f"{service_name} requires a second-factor verification step."
    return None


async def login_form_visible(page: Page) -> bool:
    selectors = [
        'input[autocomplete="username"]',
        'input[type="email"]',
        'input[name*="username" i]',
        'input[id*="username" i]',
        'input[name*="email" i]',
        'input[id*="email" i]',
        'input[name*="user" i]',
        'input[id*="user" i]',
        'input[type="password"]',
        'input[name*="password" i]',
        'input[id*="password" i]',
        'button[type="submit"]',
        'input[type="submit"]',
    ]
    for selector in selectors:
        if await page.locator(selector).count():
            return True
    return False


async def login_if_needed(
    page: Page, username: str, password: str, service_name: str
) -> None:
    password_input = page.locator('input[type="password"]').first
    try:
        await password_input.wait_for(state="visible", timeout=30_000)
    except PlaywrightTimeoutError:
        if not await login_form_visible(page):
            raise RuntimeError(
                f"The {service_name} login page did not render a login form. "
                f"Current URL: {page.url.split('?')[0]}"
            )
        raise RuntimeError(
            f"The {service_name} login form appeared, but its password field did not become visible."
        )

    if service_name == "AMBOSS":
        await dismiss_amboss_consent(page)

    user_found = await fill_first(
        page,
        [
            'input[autocomplete="username"]',
            'input[type="email"]',
            'input[name*="username" i]',
            'input[id*="username" i]',
            'input[name*="email" i]',
            'input[id*="email" i]',
            'input[name*="user" i]',
            'input[id*="user" i]',
        ],
        username,
    )
    if not user_found:
        raise RuntimeError("Login form is visible, but its username/email field was not found.")

    await password_input.fill(password)
    login_form = password_input.locator("xpath=ancestor::form[1]")
    submit = login_form.locator('button[type="submit"], input[type="submit"]').first
    if await submit.count() and await submit.is_visible():
        await submit.click()
    else:
        submit_button = page.get_by_role(
            "button", name=re.compile(r"log\s*in|sign\s*in", re.I)
        ).first
        if not await submit_button.count() or not await submit_button.is_visible():
            raise RuntimeError("Login form is visible, but its submit button was not found.")
        await submit_button.click()
    await page.wait_for_load_state("domcontentloaded")

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            await password_input.wait_for(state="hidden", timeout=3_000)
            return
        except PlaywrightTimeoutError:
            current_url = page.url.lower()
            body = await page.locator("body").inner_text()
            reason = login_failure_reason(body, service_name)
            if reason:
                alert_visible = await page.locator(
                    '[role="alert"], [aria-live="assertive"]'
                ).count()
                detail = " A login alert is visible." if alert_visible else " No login alert was detected."
                raise RuntimeError(
                    reason + detail + " Check the account login manually; do not share its password."
                )
            if not await login_form_visible(page):
                return
            if "/login" not in current_url and not re.search(r"sign in|log in|continue", body, re.I):
                return
            await page.wait_for_timeout(1_000)

    body = await page.locator("body").inner_text()
    reason = login_failure_reason(body, service_name)
    if reason:
        alert_visible = await page.locator(
            '[role="alert"], [aria-live="assertive"]'
        ).count()
        detail = " A login alert is visible." if alert_visible else " No login alert was detected."
        raise RuntimeError(
            reason + detail + " Check the account login manually; do not share its password."
        )
    raise RuntimeError(
        f"The {service_name} login form remained visible after submission. "
        "The browser never left the login screen. Check the account login manually; do not share its password."
    )


async def dismiss_amboss_consent(page: Page) -> None:
    consent_heading = page.get_by_text(
        re.compile(r"^your privacy settings$", re.I)
    ).first
    if not await consent_heading.count() or not await consent_heading.is_visible():
        return

    safe_choices = (
        re.compile(r"reject all|except essential", re.I),
        re.compile(r"only\s+(?:allow\s+)?(?:necessary|essential)|(?:necessary|essential)\s+only", re.I),
        re.compile(r"reject\s+(?:all|optional|non[- ]essential)|decline\s+(?:all|optional)", re.I),
    )
    for choice in safe_choices:
        button = page.get_by_role("button", name=choice).first
        if await button.count() and await button.is_visible():
            await button.click()
            await button.wait_for(state="hidden", timeout=10_000)
            return

    labels = await page.get_by_role("button").all_inner_texts()
    raise RuntimeError(
        "AMBOSS showed a consent dialog without a necessary-only/reject option. "
        f"Visible choices: {labels}"
    )


def extract_mksap_completed_count(text: str) -> int | None:
    normalized = re.sub(r"\s+", " ", text).strip()
    patterns = (
        r"(?i)([\d,]+)\s*(?:completed|answered)?\s*questions?(?:\s*review)?\b",
        r"(?i)(?:completed|answered)\s+questions?\s*[:\-]?\s*([\d,]+)\b",
        r"(?i)questions?\s+(?:completed|answered)\s*[:\-]?\s*([\d,]+)\b",
        r"(?i)(?:your\s+progress:?)?\s*([\d,]+)\s+(?:completed|answered)\s+questions?(?:\s*review)?\b",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized)
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def extract_amboss_activity(text: str) -> dict[str, Any]:
    bank = extract_amboss_bank(text)
    normalized = re.sub(r"\s+", " ", text).strip()
    attempts_match = re.search(
        r"(?i)overall[,]?\s+you\s+answered\s+([\d,]+)\s+attempts?\s+across\s+([\d,]+)\s+unique\s+questions?\b",
        normalized,
    )
    if attempts_match:
        return {
            "bank": bank,
            "count": int(attempts_match.group(1).replace(",", "")),
            "metric": "answer_attempts",
            "attempts": int(attempts_match.group(1).replace(",", "")),
            "unique_questions": int(attempts_match.group(2).replace(",", "")),
        }

    count_match = re.search(
        r"(?i)questions?\s+answered\s+([\d,]+)\s+out\s+of\s+([\d,]+)",
        normalized,
    )
    if not count_match:
        raise RuntimeError("Could not find the AMBOSS questions-answered count.")
    count = int(count_match.group(1).replace(",", ""))
    return {
        "bank": bank,
        "count": count,
        "metric": "displayed_questions_answered_unspecified",
        "attempts": None,
        "unique_questions": None,
    }


def extract_amboss_bank(text: str) -> str:
    for line in text.splitlines():
        match = re.fullmatch(
            r"\s*your\s+performance\s+analysis\s+for\s+(.{1,100}?)\s*",
            line,
            re.I,
        )
        if match:
            bank = re.sub(r"\s+", " ", match.group(1)).strip(" .:-")
            if bank:
                return bank
    if not re.search(r"(?im)^\s*your\s+performance\s+analysis\s+for\b", text):
        raise RuntimeError("Could not identify the AMBOSS bank on the performance analysis page.")
    raise RuntimeError(
        "AMBOSS performance analysis heading did not contain a bounded bank name."
    )


def extract_amboss_count(text: str) -> tuple[str, int]:
    """Compatibility wrapper for callers that only need the legacy count."""
    activity = extract_amboss_activity(text)
    return activity["bank"], activity["count"]


async def read_mksap_count(page: Page, username: str, password: str) -> int:
    await page.goto("https://mksap.acponline.org/login", wait_until="domcontentloaded")
    await login_if_needed(page, username, password, "MKSAP")

    response = await page.goto(
        "https://mksap.acponline.org/app/question-bank",
        wait_until="domcontentloaded",
    )
    for _ in range(12):
        try:
            await page.wait_for_function(
                r"""() => document.body && (
                    /[\d,]+\s+(?:completed|answered)\s+questions?/i.test(document.body.innerText) ||
                    /questions?\s+(?:completed|answered)/i.test(document.body.innerText) ||
                    /[\d,]+\s+questions?\s+(?:completed|answered)/i.test(document.body.innerText)
                )""",
                timeout=5_000,
            )
        except PlaywrightTimeoutError:
            pass
        text = await page.locator("body").inner_text()
        count = extract_mksap_completed_count(text)
        if count is not None:
            return count
        await page.wait_for_timeout(2_000)

    text = await page.locator("body").inner_text()
    count_lines = [
        line.strip()
        for line in text.splitlines()
        if re.search(r"completed|answered|progress|total|question", line, re.I)
    ][:10]
    if not count_lines:
        count_lines = ["No count-related text was visible."]
    raise RuntimeError(
        f"Could not find the MKSAP completed-question count. Text clues: {count_lines}. "
        + await mksap_page_context(page, response.status if response else None)
    )


async def read_amboss_count(page: Page, email: str, password: str) -> dict[str, Any]:
    await page.goto("https://next.amboss.com/us/login", wait_until="domcontentloaded")
    await login_if_needed(page, email, password, "AMBOSS")

    await page.goto("https://next.amboss.com/us/analysis", wait_until="domcontentloaded")
    await page.wait_for_timeout(5_000)

    for _ in range(12):
        text = await page.locator("body").inner_text()
        try:
            return extract_amboss_activity(text)
        except RuntimeError:
            await page.wait_for_timeout(2_000)

    text = await page.locator("body").inner_text()
    clues = [
        line.strip()
        for line in text.splitlines()
        if re.search(r"question|answered|analysis|performance|bank", line, re.I)
    ][:20]
    raise RuntimeError(
        "Could not identify the AMBOSS bank or question-count text on the analysis page. "
        f"URL: {page.url.split('?')[0]}; text clues: {clues}"
    )


def local_schedule_targets(day: datetime) -> list[datetime]:
    local_day = day.astimezone(EASTERN).date()
    return [
        datetime.combine(local_day, datetime.min.time(), tzinfo=EASTERN).replace(
            hour=hour
        )
        for hour in (9, 12, 18, 23)
    ]


def wait_for_scheduled_window(now: datetime | None = None) -> None:
    """Keep the legacy CLI flag, but never reject delayed scheduled runs."""
    pass


def write_json_if_changed(path: Path, data: dict[str, Any]) -> bool:
    encoded = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text() == encoded:
        return False
    path.write_text(encoded)
    return True


def amboss_metric_change(activity: dict[str, Any], metadata_out: Path = META_OUT) -> str | None:
    if not metadata_out.exists():
        return None
    metadata = json.loads(metadata_out.read_text())
    bank_metadata = (
        metadata.get("providers", {})
        .get("amboss", {})
        .get("banks", {})
        .get(activity["bank"], {})
    )
    previous_metric = bank_metadata.get("count_metric")
    if previous_metric and previous_metric != activity["metric"]:
        return (
            f"AMBOSS metric changed for {activity['bank']!r} from "
            f"{previous_metric!r} to {activity['metric']!r}; retaining the previous "
            "cumulative series rather than mixing metrics."
        )
    return None


def record_counts(
    mksap: int | None,
    amboss: dict[str, Any] | None,
    fetched_at: datetime | None = None,
    out: Path = OUT,
    metadata_out: Path = META_OUT,
) -> tuple[bool, bool]:
    fetched_at = fetched_at or datetime.now(timezone.utc)
    fetched_at = fetched_at.astimezone(timezone.utc)
    snapshot_date = fetched_at.astimezone(EASTERN).date().isoformat()
    data = json.loads(out.read_text()) if out.exists() else {"mksap": {}, "amboss": {}}
    had_mksap_snapshots = bool(data.get("mksap"))
    had_amboss_snapshots = data.get("amboss", {})
    metadata = (
        json.loads(metadata_out.read_text())
        if metadata_out.exists()
        else {
            "version": 1,
            "timezone": "UTC",
            "snapshot_date_semantics": (
                "Date keys in question_counts.json are fetch dates for cumulative "
                "snapshots, not dates of study."
            ),
            "providers": {"mksap": {}, "amboss": {"banks": {}}},
        }
    )

    if mksap is not None:
        data.setdefault("mksap", {})[snapshot_date] = mksap
        mksap_metadata = metadata.setdefault("providers", {}).setdefault(
            "mksap", {}
        )
        if "count_metric" not in mksap_metadata and had_mksap_snapshots:
            mksap_metadata["historical_metric_continuity"] = (
                "unverified_before_first_metadata_snapshot"
            )
        mksap_metadata.update(
            {
                "last_fetched_at": fetched_at.isoformat(timespec="seconds"),
                "count_metric": "displayed_completed_questions",
                "attempts_vs_unique": "not exposed by the page counter",
            }
        )

    if amboss is not None:
        bank = amboss["bank"]
        data.setdefault("amboss", {}).setdefault(bank, {})[snapshot_date] = amboss["count"]
        provider_metadata = metadata.setdefault("providers", {}).setdefault(
            "amboss", {"banks": {}}
        )
        bank_metadata = provider_metadata.setdefault("banks", {}).setdefault(bank, {})
        if "count_metric" not in bank_metadata and had_amboss_snapshots.get(bank):
            bank_metadata["historical_metric_continuity"] = (
                "unverified_before_first_metadata_snapshot"
            )
        bank_metadata.update(
            {
                "last_fetched_at": fetched_at.isoformat(timespec="seconds"),
                "count_metric": amboss["metric"],
                "attempts": amboss["attempts"],
                "unique_questions": amboss["unique_questions"],
            }
        )

    return write_json_if_changed(out, data), write_json_if_changed(metadata_out, metadata)


async def fresh_page(browser: Any) -> tuple[Any, Page]:
    # A brand-new Playwright context is isolated by default, so cached cookies/sessions
    # cannot reorder the menu or leave a stale logged-in state for the next scrape.
    context = await browser.new_context()
    return context, await context.new_page()


async def fetch_provider(
    provider: str, operation: Any, failures: dict[str, str]
) -> Any | None:
    try:
        return await operation()
    except Exception as exc:
        failures[provider] = str(exc) or type(exc).__name__
        return None


def required_credential(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Required {name} secret is not configured.")
    return value


async def scrape() -> None:
    if async_playwright is None:
        raise RuntimeError("playwright is not installed. Install it with 'pip install playwright'.")

    failures: dict[str, str] = {}
    mksap_count: int | None = None
    amboss_activity: dict[str, Any] | None = None
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            async def fetch_mksap() -> int:
                context, page = await fresh_page(browser)
                try:
                    return await read_mksap_count(
                        page,
                        required_credential("MKSAP_USERNAME"),
                        required_credential("MKSAP_PASSWORD"),
                    )
                finally:
                    await page.close()
                    await context.close()

            async def fetch_amboss() -> dict[str, Any]:
                context, page = await fresh_page(browser)
                try:
                    return await read_amboss_count(
                        page,
                        required_credential("AMBOSS_EMAIL"),
                        required_credential("AMBOSS_PASSWORD"),
                    )
                finally:
                    await page.close()
                    await context.close()

            mksap_count = await fetch_provider("MKSAP", fetch_mksap, failures)
            amboss_activity = await fetch_provider(
                "AMBOSS", fetch_amboss, failures
            )
        finally:
            await browser.close()

    if mksap_count is not None or amboss_activity is not None:
        if amboss_activity is not None:
            metric_error = amboss_metric_change(amboss_activity)
            if metric_error:
                failures["AMBOSS"] = metric_error
                amboss_activity = None
        record_counts(mksap_count, amboss_activity)
    for provider in ("MKSAP", "AMBOSS"):
        if provider in failures:
            print(f"{provider} fetch failed: {failures[provider]}", file=sys.stderr)
        else:
            print(f"{provider} fetch succeeded.")
    if failures:
        raise RuntimeError(
            "One or more provider fetches failed: " + ", ".join(failures)
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scheduled", action="store_true")
    args = parser.parse_args()
    if args.scheduled:
        wait_for_scheduled_window()
    asyncio.run(scrape())


if __name__ == "__main__":
    main()