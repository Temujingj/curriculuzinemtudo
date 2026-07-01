import time
import traceback
from datetime import timedelta
from pathlib import Path
from typing import Any, List, Tuple

from playwright.sync_api import Page

from config.app_config import (
    COLLECT_INFO_MODE,
    EASY_APPLY_ONLY_MODE,
    MAX_APPLIES_NUM,
    MINIMUM_WAIT_TIME_SEC,
    MONKEY_MODE,
    TEST_MODE,
)
from config.constants import COVER_LETTER_DIR, OUTPUT_DIR_INDEED, RESUME_DIR, SEARCH_CONFIG_FILE
from config.logger_config import logger
from src.dashboard.runtime import StopRequested, emit_event
from src.job_manager.indeed.easy_applier_indeed import IndeedEasyApplier
from src.job_manager.job_manager import BaseJobManager
from src.pydantic_models.job_models import Job
from src.utils.browser_utils import (
    debug_capture,
    find_element_safely,
    find_elements_safely,
    safe_click,
)
from src.utils.utils import async_pause, load_yaml_file, sanitize_text

search_config = load_yaml_file(SEARCH_CONFIG_FILE)
logger.info(f"Maximum allowed number of applications: {MAX_APPLIES_NUM}")

INDEED_JOB_CARD_SELECTOR = (
    "div.job_seen_beacon, "
    "div[data-testid='jobcard-wrapper'], "
    "div.cardOutline, "
    "li div[data-jk], "
    "div.slider_item, "
    "div[data-testid^='job-card-'], "
    "li.css-5lfssm"
)
INDEED_JOB_TITLE_SELECTOR = (
    "h2.jobTitle a, "
    "h2.jobTitle a span[title], "
    "a[data-jk], "
    "a.jcs-JobTitle, "
    "h2 a.jcs-JobTitle, "
    "[data-testid='jobTitle'] a, "
    "a[id^='job_']"
)
INDEED_COMPANY_SELECTOR = "[data-testid='company-name'], .companyName"
INDEED_LOCATION_SELECTOR = "[data-testid='text-location'], .companyLocation"
INDEED_EASY_APPLY_BADGE = "span.iaLabel, [data-testid='ia-badge']"
INDEED_APPLY_BUTTON = (
    "span.indeed-apply-status-not-applied button, "
    "button[aria-label*='Apply with Indeed'], "
    "button[aria-label*='Candidatar'], "
    "button[aria-label*='Candidate-se'], "
    "button[aria-label*='Candidatar-se'], "
    "button:has-text('Candidatar'), "
    "button:has-text('Candidate-se'), "
    "button:has-text('Candidatar-se'), "
    "button[aria-label*='Indeed Apply'], "
    "#indeedApplyButton, "
    "[data-testid='indeedApplyButton-test'], "
    ".jobsearch-IndeedApplyButton-buttonWrapper"
)
INDEED_NEXT_PAGE_SELECTOR = (
    "a[data-testid='pagination-page-next'], "
    "nav[role='navigation'] a[aria-label='Next Page'], "
    "nav[role='navigation'] a[aria-label='Proxima pagina'], "
    "a[aria-label='Proximo'], "
    "a[aria-label='Proxima']"
)


class IndeedJobManager(BaseJobManager):
    """Class for searching and sending applications to employers on Indeed"""

    def __init__(
        self, page: Page, linkedin_email: str, resume_anonymizer: Any, search_component: Any
    ):
        logger.info("Initializing IndeedJobManager")
        self.page = page
        self.email = linkedin_email  # reuses the same parameter name for interface compatibility
        self.resume_anonymizer = resume_anonymizer
        self.search_component = search_component
        self.llm_answerer_component = None
        self.llm_agent_component = None
        self.resume_generator_manager = None
        self.pause_checker = None
        self.jobs_no_info: List[Any] = []
        self.job_key_skills: List[str] = []
        self.interesting_jobs: List[Any] = []
        self.page_num = 0
        self.total_discovered_jobs = 0
        self.error_num = 0
        self.total_applies_num = 0
        self.applies_num = 0
        self.success_applies_num = 0
        self.resume_recommendations = ""
        self.submitted_resume_path = None

        logger.info("IndeedJobManager successfully initialized")

    # ------------------------------------------------------------------
    # Interface methods (same signatures as LinkedIn LinkedInJobManager)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Main application loop
    # ------------------------------------------------------------------

    async def start_applying(self) -> None:
        """Main loop: iterate over locations and apply to jobs.

        Navigates the same browser page to each location's search URL.
        Does NOT close/create pages to avoid TargetClosedError cascades.
        """
        # define the start time of the search
        if self.cache.last_run:
            last_run = self.cache.get_last_run_datetime()
            # if this is not the first launch - increase the time of the last search by 24 hours
            # and write it as the last search (to avoid the drift of the start time of the program)
            self.cache.last_run = (last_run + timedelta(hours=24)).isoformat()
        else:
            self.cache.update_last_run()
        result = "Ok"
        # write recommendations for improving the resume
        self.resume_improvement_recommendations()

        # collect locations from the search customizer (e.g. Fortaleza → Ceara → Remoto)
        locations = self.search_component.get_locations()
        if not locations:
            locations = [""]  # fallback: use whatever location is already in the URL

        for location in locations:
            if self.success_applies_num >= self.max_applies_num:
                break

            logger.info(f"--- Switching to location: '{location}' ---")

            try:
                # Navigate the existing page to the new location's search URL
                await self.search_component.navigate_to_location_search(location)

                # Reset page counter for this location
                self.page_num = 0

                # continue until the max applications are reached or pages exhausted
                while self.success_applies_num < self.max_applies_num and self.applies_num < 400:
                    if self.pause_checker:
                        await self.pause_checker()

                    vacancies = await self.get_vacancies_from_page()
                    if len(vacancies) == 0:
                        if self.page_num == 0:
                            logger.warning(f"No vacancies found for '{location}'")
                        break

                    for vacancy in vacancies:
                        if self.pause_checker:
                            await self.pause_checker()
                        try:
                            result = await self.apply_job(vacancy)
                            if result == "Limit":
                                logger.warning("Maximum number of applications reached")
                                break
                        except StopRequested:
                            raise
                        except Exception:
                            tb_str = traceback.format_exc()
                            logger.error(f"Unknown error on the page: {self.page.url}\n{tb_str}")
                            await debug_capture(self.page, "apply_loop_error")
                            if self.error_num == MAX_APPLIES_NUM:
                                logger.error(
                                    f"Critical number of consecutive errors {MAX_APPLIES_NUM}"
                                )
                                result = "Error"
                                break
                            else:
                                self.error_num += 1
                            continue
                        else:
                            self.error_num = 0

                    if result == "Limit" or result == "Error":
                        break
                    if not await self._go_to_next_page():
                        break

            except Exception as e:
                logger.error(
                    f"Error processing location '{location}': {e}", exc_info=True
                )
                await debug_capture(self.page, f"location_error_{location}")
                continue

            if result in ("Limit", "Error"):
                break

        logger.info(f"Applications sent: {self.success_applies_num}")
        logger.info("Ending the work.")
        await self.send_report(result)

    async def get_vacancies_from_page(self) -> List[Any]:
        """Return all job card elements on the current page"""
        try:
            await self.page.wait_for_selector(INDEED_JOB_CARD_SELECTOR, timeout=15000)
            await self._scroll_left_panel()
            cards = await find_elements_safely(self.page, INDEED_JOB_CARD_SELECTOR)
            if not cards:
                return []
            # Indeed's slider DOM can render multiple div.job_seen_beacon elements for
            # the same job (compact card + pre-fetched detail view). Deduplicate by
            # data-jk so each job is only processed once.
            seen_jks: set = set()
            unique_cards = []
            for card in cards:
                title_el = await find_element_safely(card, INDEED_JOB_TITLE_SELECTOR, timeout=500)
                jk = (await title_el.get_attribute("data-jk") or "") if title_el else ""
                if jk:
                    if jk in seen_jks:
                        continue
                    seen_jks.add(jk)
                unique_cards.append(card)
            self.total_discovered_jobs += len(unique_cards)
            emit_event(
                "jobs_discovered",
                f"Found {len(unique_cards)} jobs on page {self.page_num}",
                count=len(unique_cards),
                total_discovered=self.total_discovered_jobs,
                page_num=self.page_num,
            )
            return unique_cards
        except Exception as e:
            logger.warning(f"Could not find job cards: {e}")
            await debug_capture(self.page, "vacancies_not_found")
            return []

    async def _scroll_left_panel(self) -> None:
        """Scroll the full page to trigger lazy-loading of job cards"""
        await self.page.evaluate(
            """
            () => new Promise((resolve) => {
                const distance = document.body.scrollHeight;
                const durationMs = 2000;
                const startTime = performance.now();
                function step(now) {
                    const progress = Math.min((now - startTime) / durationMs, 1);
                    window.scrollTo(0, distance * progress);
                    if (progress < 1) requestAnimationFrame(step);
                    else resolve();
                }
                requestAnimationFrame(step);
            })
            """
        )
        await async_pause(1, 2)
        await self.page.evaluate("() => window.scrollTo(0, 0)")

    async def apply_job(self, vacancy: Any) -> str:
        """Process a single Indeed job card"""
        evaluation = {"interest_score": None, "interest_reason": None, "skills": None}
        job = await self._extract_job_from_card(vacancy)
        if job is None:
            logger.warning("Could not extract job from card, skipping silently")
            return "Skip"

        already_seen, reason = self._job_is_already_seen(job)
        if already_seen:
            logger.info(
                f"Skipping already seen job: {job.job_title} at {job.company_name} ({reason})"
            )
            await self._handle_apply_result(("Skip", reason), job, evaluation=evaluation)
            return "Skip"

        if self.search_component.is_job_blacklisted(job.job_title, job.company_name, job.location):
            logger.info(f"Skipping blacklisted job: {job.job_title} at {job.company_name}")
            await self._handle_apply_result(
                ("Skip", "Vacancy in the blacklist"), job, evaluation=evaluation
            )
            return "Skip"

        if job.apply_method != "easy_apply" and EASY_APPLY_ONLY_MODE and not COLLECT_INFO_MODE:
            logger.info(f"Skipping external apply job: {job.job_title} at {job.company_name}")
            await self._handle_apply_result(
                ("Skip", "External apply not allowed"), job, evaluation=evaluation
            )
            return "Skip"

        minimum_job_time = time.time() + MINIMUM_WAIT_TIME_SEC
        new_page = await self.page.context.new_page()
        try:
            await new_page.goto(job.url, wait_until="domcontentloaded")
            await async_pause(1, 2)
            job.job_description = await self._extract_job_description_from_page(new_page)
            job.company_description = await self._extract_company_description(new_page)

            if MONKEY_MODE is True and COLLECT_INFO_MODE is False:
                job_is_interesting = True
                score, reasoning = 0, "Monkey mode"
                logger.info(
                    "Monkey mode is enabled and Collect info mode is disabled, applying to all vacancies"
                )
            else:
                interest_result = self.llm_answerer_component.job_is_interesting(job.model_dump())
                if interest_result is None:
                    apply_result = ("Error", "Error while determining if job is interesting")
                    await self._handle_apply_result(apply_result, job, evaluation=evaluation)
                    return "Error"
                job_is_interesting, score, reasoning = interest_result

            evaluation["interest_score"] = int(score) if str(score).isdigit() else 0
            evaluation["interest_reason"] = reasoning

            if not job_is_interesting:
                logger.info(f"Skipping uninteresting job: {job.job_title} at {job.company_name}")
                await self._handle_apply_result(("Skip", reasoning), job, evaluation=evaluation)
                return "Skip"
            # update the list of required skills for the vacancy and save job info to file
            # only if the vacancy was scored and considered interesting
            if int(score) > 0:
                # extract skills from the vacancy
                job.skills = self._extract_skills_from_vacancy(job)
                self._update_skill_stat(self.job_key_skills)
                evaluation["skills"] = self.job_key_skills
                # set the vacancy to answerer
                if COLLECT_INFO_MODE is True:
                    self._save_interesting_job(job, score, reasoning)

            if COLLECT_INFO_MODE:
                logger.info(
                    "We are in the mode of collecting skill statistics or searching for "
                    "interesting jobs - do not apply to the vacancy"
                )
                return "Ok"

            self.llm_answerer_component.set_job(job.model_dump())
            self.submitted_resume_path = None

            if not EASY_APPLY_ONLY_MODE and job.apply_method == "external":
                if TEST_MODE:
                    apply_result = "Skip", "Test mode"
                else:
                    apply_url = await self._get_button_link(new_page)
                    apply_result = await self.llm_agent_component.apply_to_job(apply_url)
            else:
                apply_result = await self.easy_apply(job, new_page)

            if self.submitted_resume_path:
                evaluation["submitted_resume_path"] = self.submitted_resume_path
            result, reason = apply_result
            if result == "Skip" and reason.startswith("Could not"):
                self._collect_job_info(job.job_title, job.company_name, job.url, reason)
            await self._handle_apply_result(apply_result, job, evaluation=evaluation)
            if self.success_applies_num >= self.max_applies_num:
                logger.info(
                    f"The maximum number of applications has been reached: "
                    f"{self.success_applies_num}/{self.max_applies_num}"
                )
                return "Limit"
            return result
        finally:
            # if the page was processed faster than the minimum time -
            # wait until this time is over
            time_left = int(minimum_job_time - time.time())
            if time_left > 0:
                await async_pause(time_left, time_left + 1)
            await new_page.close()
            await self.page.bring_to_front()

    async def easy_apply(self, job: Job, page: Any = None) -> Tuple[str, str]:
        """Delegate application to IndeedEasyApplier"""
        easy_applier_component = IndeedEasyApplier(
            page=page,
            gpt_answerer=self.llm_answerer_component,
            resume_anonymizer=self.resume_anonymizer,
            resume_generator_manager=self.resume_generator_manager,
            pause_checker=self.pause_checker,
            answers_file=Path(OUTPUT_DIR_INDEED) / "answers.yaml",
            resume_dir=Path(RESUME_DIR),
            cover_letter_dir=Path(COVER_LETTER_DIR),
            test_mode=TEST_MODE,
        )
        apply_result, self.submitted_resume_path = await easy_applier_component.apply_to_job(job)
        return apply_result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _extract_job_from_card(self, card: Any) -> Job | None:
        """Extract job data from an Indeed job card element

        Uses JS evaluate inside the card element for reliable extraction
        across different Indeed regional DOM variants (br.indeed.com, etc.).
        """
        try:
            # Use JS evaluate to reliably extract title info from the card element,
            # bypassing Playwright locator chaining issues with complex DOM structures.
            job_info = await card.evaluate(
                """(el) => {
                    const selectors = [
                        'a[data-jk]',
                        'a.jcs-JobTitle',
                        'h2 a',
                        'a[id^="job_"]',
                        '[data-testid="jobTitle"] a',
                    ];
                    for (const sel of selectors) {
                        const a = el.querySelector(sel);
                        if (a && a.textContent.trim()) {
                            return {
                                title: a.textContent.trim(),
                                jk: a.getAttribute('data-jk') || '',
                                href: a.getAttribute('href') || '',
                            };
                        }
                    }
                    return null;
                }"""
            )
            if not job_info:
                logger.warning(
                    "Could not find job title element in card; title selectors "
                    "may need updating for this Indeed region"
                )
                await debug_capture(self.page, "title_not_found_in_card")
                return None

            title = job_info["title"]
            jk = job_info["jk"]
            href = job_info["href"]
            if jk and "0123456789abcdef" in "".join(sorted(jk)):
                return None
            if jk:
                job_url = f"https://br.indeed.com/viewjob?jk={jk}"
            else:
                job_url = (
                    href
                    if href.startswith("http")
                    else f"https://br.indeed.com{href}"
                )

            # Extract company and location via JS for reliability
            company_info = await card.evaluate(
                """(el) => {
                    const sel = el.querySelector('[data-testid="company-name"]') || el.querySelector('.companyName');
                    return sel ? sel.textContent.trim() : '';
                }"""
            )
            company = company_info or ""

            location_info = await card.evaluate(
                """(el) => {
                    const sel = el.querySelector('[data-testid="text-location"]') || el.querySelector('.companyLocation');
                    return sel ? sel.textContent.trim() : '';
                }"""
            )
            location = location_info or ""

            logger.info(
                f"Extracted job card: title={title!r}, company={company!r}, "
                f"location={location!r}, jk={jk!r}"
            )

            # Check for easy apply badge on card first
            easy_apply_badge = await find_element_safely(
                card, INDEED_EASY_APPLY_BADGE, timeout=1000
            )
            if easy_apply_badge:
                apply_method = "easy_apply"
            else:
                # Click the card to open detail panel and check for apply button.
                # Use JS click on the title anchor element within the card.
                await card.evaluate(
                    """(el) => {
                        el.scrollIntoView({block: 'center'});
                        const a = el.querySelector('a[data-jk]') || el.querySelector('a.jcs-JobTitle') || el.querySelector('a[id^="job_"]');
                        if (a) a.click();
                    }"""
                )
                await async_pause(0.5, 1)
                apply_button = await find_element_safely(
                    self.page, INDEED_APPLY_BUTTON, timeout=6000
                )
                apply_method = "easy_apply" if apply_button else "external"

            job = Job(
                job_title=sanitize_text(title),
                company_name=sanitize_text(company),
                location=sanitize_text(location),
                url=job_url,
                apply_method=apply_method,
            )
            return job

        except Exception as e:
            logger.warning(
                f"Failed to extract job from card (title not yet parsed): {e}"
            )
            await debug_capture(self.page, "extract_job_error")
            return None

    async def _extract_job_description_from_page(self, page: Any) -> str:
        """Extract job description text from an Indeed job detail page"""
        selectors = [
            "#jobDescriptionText",
            "[data-testid='jobsearch-jobDescriptionText']",
            ".jobsearch-jobDescriptionText",
            "#job-description",
        ]
        for selector in selectors:
            try:
                el = await find_element_safely(page, selector, timeout=3000)
                if el:
                    text = await el.text_content()
                    if text:
                        return text.strip()
            except Exception:
                continue
        logger.debug("Could not extract job description from Indeed page")
        return ""

    async def _extract_company_description(self, page: Any) -> str:
        """Extract company description from the 'About the company' section of an Indeed job page"""
        selectors = [
            "[data-testid='jobsearch-CompanyInfoContainer']",
            "#companyInfo",
            ".jobsearch-CompanyInfoWithoutHeaderImage",
            ".jobsearch-CompanyInfoContainer",
        ]
        for selector in selectors:
            try:
                el = await find_element_safely(page, selector, timeout=2000)
                if el:
                    text = await el.text_content()
                    if text:
                        text = text.strip()
                        if len(text) > 20:
                            logger.debug(f"Found company description using selector: {selector}")
                            return text
            except Exception:
                continue
        logger.debug("Could not extract company description from Indeed page")
        return ""

    async def _get_button_link(self, page: Any) -> str:
        """Click the external apply button and return the URL it opens in a new tab."""
        apply_selectors = [
            "a[data-testid='applyButton']",
            "a[aria-label*='Apply on']",
            "a[aria-label*='Candidatar']",
            "a[aria-label*='Candidate-se']",
            "a:has-text('Candidatar')",
            "a:has-text('Candidate-se')",
            ".ia-BasePage-applyButton",
            "a[data-jk][href*='apply']",
        ]
        for selector in apply_selectors:
            try:
                elements = await find_elements_safely(page, selector)
                for button in elements:
                    if not (await button.is_visible() and await button.is_enabled()):
                        continue
                    async with page.context.expect_page() as new_page_info:
                        await button.click(timeout=3000)
                    new_page = await new_page_info.value
                    await async_pause()
                    link = new_page.url
                    await new_page.close()
                    logger.debug(f"External apply link obtained: {link}")
                    return link
            except Exception as e:
                logger.debug(f"Failed to get external apply link with selector {selector!r}: {e}")
                continue
        logger.warning("Could not find external apply button on Indeed job page")
        return ""

    async def _dismiss_overlays(self) -> None:
        """Dismiss Indeed overlay portals that intercept clicks"""
        for selector in ["ifl-portal", "div.gnav-hovbc7"]:
            try:
                count = await self.page.locator(selector).count()
                if count > 0:
                    await self.page.evaluate(
                        f"document.querySelectorAll('{selector}').forEach(el => el.remove())"
                    )
                    logger.debug(f"Dismissed {count} overlay(s) matching '{selector}'")
            except Exception:
                pass

    async def _go_to_next_page(self) -> bool:
        """Click next page button. Returns True if navigated, False if last page reached."""
        try:
            next_btn = await find_element_safely(self.page, INDEED_NEXT_PAGE_SELECTOR, timeout=5000)
            if not next_btn:
                logger.info("No next page button found - reached last page")
                return False
            await self._dismiss_overlays()
            clicked = await safe_click(self.page, INDEED_NEXT_PAGE_SELECTOR, timeout=5000)
            if not clicked:
                logger.debug("Normal click failed, retrying with force")
                await next_btn.click(force=True, timeout=5000)
            await self.page.wait_for_load_state("domcontentloaded")
            await async_pause(1, 2)
            self.page_num += 1
            logger.info(f"Moved to page {self.page_num + 1}")
            emit_event(
                "page_changed", f"Moving to page {self.page_num + 1}", page_num=self.page_num
            )
            return True
        except Exception as e:
            logger.warning(f"Could not navigate to next page: {e}")
            await debug_capture(self.page, "next_page_error")
            return False
