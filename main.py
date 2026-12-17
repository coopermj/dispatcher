#!/usr/bin/env python3
"""
The Dispatch Email to PDF Converter - Modular Version
Main entry point for the application
"""

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

# Import modules
from modules import (
    AuthManager, EmailHandler, BrowserManager,
    TrackingManager, ReMarkableManager, WebsiteScanner, LinkProcessor
)
from modules.utils import (
    setup_logging, create_safe_pdf_filename,
    create_summary_report, check_dependencies,
    format_file_size, get_file_info
)
from modules.alerts import record_failure, alert_on_failures
from config.settings import (
    OUTPUT_DIR, DEFAULT_MAX_EMAILS, DEFAULT_FORCE_REPROCESS,
    DEFAULT_UPLOAD_TO_REMARKABLE, SLEEP_BETWEEN_CONVERSIONS,
    DEFAULT_RMAPI_PATH, PROCESSING_MODE, MAX_ARTICLES, FOLLOW_ARTICLE_LINKS,
    MAX_CONCURRENT_CONVERSIONS, PRUNE_NEWS_ENABLED, PRUNE_NEWS_DAYS,
    DISPATCH_EMAIL_TRACKING_FILE, RETRY_UPLOADS_PER_RUN, DISK_FREE_MIN_GB
)
from email_converter import run_email_converter

# Exit status for "the run failed, but main.py already sent its failure report".
# run_pipeline.sh skips its own crash alert on this code so a handled failure
# doesn't produce two emails; any other nonzero exit is an unreported hard crash.
EXIT_FAILURE_ALERTED = 2


async def _run_email_pipeline():
    """Run the Gmail → PDF → reMarkable pipeline without aborting the run.

    Returns True on a clean run. Per-item failures alert inside the converter;
    this wrapper alerts on a crash that escapes it, so it can't fail silently."""
    print("\n" + "=" * 65)
    print("📧 Starting email converter...")
    print("=" * 65)
    try:
        return await run_email_converter()
    except Exception as e:
        print(f"⚠️ Email converter failed: {e}")
        print(f"🔧 DEBUG: {traceback.format_exc()}")
        failures = []
        record_failure(failures, "conversion", "email pipeline crashed", str(e))
        alert_on_failures(failures, run_label="email pipeline")
        return False


class DispatchConverter:
    """Main application class that orchestrates all modules"""

    def __init__(self, rmapi_path=None, output_dir=None):
        # Initialize all managers
        self.auth_manager = AuthManager()
        self.email_handler = EmailHandler(self.auth_manager)
        self.browser_manager = BrowserManager()
        self.tracking_manager = TrackingManager()
        self.failures = []  # see modules.alerts; shared with ReMarkableManager
        self.remarkable_manager = ReMarkableManager(rmapi_path or DEFAULT_RMAPI_PATH, failures=self.failures)
        self.website_scanner = WebsiteScanner(self.browser_manager, self.tracking_manager)  # Pass tracking for early duplicate detection
        # Configuration
        self.output_dir = Path(output_dir or OUTPUT_DIR)
        self.output_dir.mkdir(exist_ok=True)
        self.processing_mode = PROCESSING_MODE

        # Statistics
        self.stats = {
            'total_emails': 0,
            'total_articles': 0,
            'successful_conversions': 0,
            'skipped_duplicates': 0,
            'failed_conversions': 0,
            'remarkable_uploads': 0,
            'remarkable_failures': 0,
            'remarkable_enabled': False,
            'processing_time': 0,
            'total_file_size': 0,
            'processing_mode': self.processing_mode,
            'total_linked_pages': 0,
            'follow_links_enabled': FOLLOW_ARTICLE_LINKS
        }

    def print_startup_banner(self):
        """Print application startup banner"""
        print("🚀 THE DISPATCH PDF CONVERTER - MODULAR VERSION")
        print("📊 Enhanced with duplicate tracking and prevention")
        print("⚙️  Configuration loaded from .env file")
        print(f"🔄 Processing mode: {self.processing_mode.upper()}")
        print("=" * 65)
        print("Features:")
        print("• Modular architecture with separate components")
        print("• .env file configuration support")
        print("• Dual mode: Email processing OR website scanning")
        print("• Enhanced PDF generation with linked page inclusion")
        print("• Tracks processed content to prevent duplicates")
        print("• Removes headers and saves authentication cookies")
        print("• Keeps the browser open throughout the entire process")
        print("• Uploads PDFs to ReMarkable News folder using rmapi")
        print("• Shows tracking summary and recently processed content")

        if FOLLOW_ARTICLE_LINKS:
            print("• 🔗 Link following enabled: Creates multi-page PDFs with referenced content")

        if self.processing_mode == 'email':
            print("\n📧 EMAIL MODE - Processing steps:")
            print("1. Load configuration from .env file")
            print("2. Load tracking data from previous runs")
            print("3. Authenticate with Google Gmail API")
            print("4. Search for emails from The Dispatch")
            print("5. Skip emails that were already processed")
            if FOLLOW_ARTICLE_LINKS:
                print("6. Convert newsletter URLs to PDFs (with linked content)")
            else:
                print("6. Convert newsletter URLs to PDFs")
        else:
            print("\n🌐 WEBSITE MODE - Processing steps:")
            print("1. Load configuration from .env file")
            print("2. Load tracking data from previous runs")
            print("3. Scan thedispatch.com for articles")
            print("4. Filter articles by age and keywords")
            print("5. Skip articles that were already processed")
            if FOLLOW_ARTICLE_LINKS:
                print("6. Convert article URLs to PDFs (with linked content)")
            else:
                print("6. Convert article URLs to PDFs")

        print("7. Upload PDFs to ReMarkable (if enabled)")
        print("8. Update tracking database")
        print("9. Generate summary report")

        print("\n📁 Files created:")
        print(f"- PDFs in: {self.output_dir}")
        print("- HTML snapshots in: debug_html/")
        print("- Cookies saved in: dispatch_cookies.json")
        print("- Tracking database: dispatch_tracking.json")
        print("\n📱 ReMarkable integration:")
        print(f"- rmapi path: {self.remarkable_manager.rmapi_path}")
        print(f"- Available: {'✅ Yes' if self.remarkable_manager.is_available() else '❌ No'}")
        print("=" * 65)

    async def initialize(self):
        """Initialize all components"""
        print("\n🔧 Initializing components...")

        # Every failure here is recorded so the caller can alert on it — an
        # expired login on the headless box must not look like a clean run.
        # Check dependencies
        if not check_dependencies():
            print("❌ Please install missing dependencies before continuing")
            record_failure(self.failures, "conversion", "initialization",
                           "missing dependencies")
            return False

        # Show tracking summary
        self.tracking_manager.print_tracking_summary()

        # Clean up tracking data
        self.tracking_manager.cleanup_tracking_data(self.output_dir)

        # For email mode, authenticate with Google
        if self.processing_mode == 'email':
            if not self.auth_manager.authenticate_google():
                print("❌ Google authentication failed")
                record_failure(self.failures, "auth", "Google Gmail",
                               "authentication failed")
                return False

        # Start browser session
        if not await self.browser_manager.start_browser_session():
            print("❌ Browser session failed to start")
            record_failure(self.failures, "conversion", "initialization",
                           "browser session failed to start")
            return False

        # Authenticate with The Dispatch (required for both modes)
        page = self.browser_manager.get_page()
        context = self.browser_manager.get_context()

        if not await self.auth_manager.authenticate_with_dispatch(page, context):
            print("❌ The Dispatch authentication failed")
            record_failure(self.failures, "auth", "The Dispatch",
                           getattr(self.auth_manager, "dispatch_auth_failure", None)
                           or "login failed")
            await self.browser_manager.close_browser_session()
            return False

        print("✅ All components initialized successfully")
        return True

    async def process_content(self, max_items=None, force_reprocess=None, upload_to_remarkable=None):
        """Main content processing function (emails or website articles)"""
        # Set defaults based on processing mode
        if self.processing_mode == 'email':
            max_items = max_items or DEFAULT_MAX_EMAILS
        else:
            max_items = max_items or MAX_ARTICLES

        force_reprocess = force_reprocess if force_reprocess is not None else DEFAULT_FORCE_REPROCESS
        upload_to_remarkable = upload_to_remarkable if upload_to_remarkable is not None else DEFAULT_UPLOAD_TO_REMARKABLE

        # Update stats
        self.stats['remarkable_enabled'] = upload_to_remarkable

        start_time = time.time()

        try:
            # Initialize all components
            if not await self.initialize():
                if not self.failures:
                    record_failure(self.failures, "conversion", "initialization", "failed")
                alert_on_failures(self.failures,
                                  run_label=f"{self.processing_mode} pipeline")
                return False

            # Get content to process based on mode
            if self.processing_mode == 'email':
                content_list = await self.get_email_content(max_items)
            else:
                content_list = await self.get_website_content(max_items)

            if content_list is None:
                print(f"❌ {self.processing_mode} search failed")
                record_failure(self.failures, "scan", f"{self.processing_mode} search",
                               "search failed — see log")
                alert_on_failures(self.failures,
                                  run_label=f"{self.processing_mode} pipeline")
                return False

            if not content_list:
                if self.processing_mode == 'email':
                    print("ℹ️  No new Dispatch emails in the search window — nothing to do")
                    return True
                # Distinguish "nothing new" from "blocked or logged out". The
                # scanner reports how many links it saw before filtering: if it
                # saw plenty and every one was already processed (a quiet Sunday
                # 17:00 slot), that's a clean run. Zero links seen is the
                # blocked/expired-cookies signature — alert, don't shrug.
                candidates = getattr(getattr(self, 'website_scanner', None), 'candidates_found', 0)
                if not isinstance(candidates, int):
                    candidates = 0
                if self.processing_mode == 'website' and candidates > 0:
                    print(f"ℹ️  Scan saw {candidates} links; all already processed or filtered — "
                          f"nothing new since the last run")
                    return True
                print(f"❌ No {self.processing_mode} content found")
                record_failure(self.failures, "scan", f"{self.processing_mode} scan",
                               "no content found")
                alert_on_failures(self.failures,
                                  run_label=f"{self.processing_mode} pipeline")
                return False

            # Filter content if not force reprocessing
            if not force_reprocess:
                original_count = len(content_list)
                content_list = [
                    content for content in content_list
                    if not self.tracking_manager.is_email_processed(content)
                ]
                skipped_count = original_count - len(content_list)
                if skipped_count > 0:
                    print(f"⏭️  {skipped_count} items already processed (use force_reprocess=True to override)")

            if not content_list:
                print("✅ All content has been processed already!")
                return True

            print(f"\n🔄 Converting {len(content_list)} items to PDF...")
            print(f"⚡ Using parallel processing with up to {MAX_CONCURRENT_CONVERSIONS} concurrent conversions")

            # Fetch the live reMarkable inventory once up front so per-item dedup checks
            # hit the cache instead of racing to refresh it across concurrent conversions.
            if upload_to_remarkable and self.remarkable_manager.is_available():
                await asyncio.to_thread(self.remarkable_manager.refresh_inventory)

            # Process items in parallel with concurrency limit
            await self.process_items_parallel(content_list)

            # Calculate processing time
            self.stats['processing_time'] = time.time() - start_time

            # Print final summary
            self.print_final_summary()

            # Re-try uploads that failed in earlier runs. An rmapi outage used to
            # leave PDFs "pending" forever (nothing retried them automatically, and
            # the local prune keeps pending files). Bounded per run.
            if upload_to_remarkable and self.remarkable_manager.is_available():
                try:
                    retried, succeeded = await asyncio.to_thread(
                        self.retry_failed_uploads,
                        max_items=RETRY_UPLOADS_PER_RUN, max_age_days=PRUNE_NEWS_DAYS)
                    if retried and succeeded < retried:
                        record_failure(self.failures, "upload",
                                       f"{retried - succeeded} pending upload(s)",
                                       "still failing on automatic retry")
                except Exception as e:
                    print(f"⚠️ Upload retry step failed (run continues): {e}")
                    record_failure(self.failures, "upload", "retry step", str(e))

            # Prune old unstarred docs from the device so News doesn't grow
            # without bound. Never lets a prune problem fail the run.
            if upload_to_remarkable and PRUNE_NEWS_ENABLED:
                try:
                    from prune_news import run_prune
                    print(f"\n🧹 Pruning unstarred dispatch docs older than {PRUNE_NEWS_DAYS} days...")
                    prune_result = await asyncio.to_thread(run_prune, confirm=True, dispatch_only=True)
                    if prune_result is None:
                        record_failure(self.failures, "rmapi", "prune step",
                                       "could not query the reMarkable device")
                    elif prune_result[1] > 0:
                        record_failure(self.failures, "prune",
                                       f"{prune_result[1]} doc(s)",
                                       "deletion failed (will retry next run)")
                except Exception as e:
                    print(f"⚠️ Prune step failed (run continues): {e}")
                    record_failure(self.failures, "prune", "prune step", str(e))

                # Local disk hygiene: give up on pending uploads older than the
                # prune window (they'd be pruned from the device within a run
                # anyway), then drop PDFs whose device fate is settled.
                try:
                    from prune_news import abandon_stale_pending, run_local_prune
                    await asyncio.to_thread(abandon_stale_pending, PRUNE_NEWS_DAYS)
                    await asyncio.to_thread(run_local_prune, days=PRUNE_NEWS_DAYS)
                except Exception as e:
                    print(f"⚠️ Local PDF cleanup failed (run continues): {e}")
                    record_failure(self.failures, "prune", "local PDF cleanup", str(e))

            # Debug snapshots/temp dirs are written on every conversion regardless
            # of upload settings; keep debug_html/ bounded.
            if PRUNE_NEWS_ENABLED:
                try:
                    from prune_news import run_debug_prune
                    await asyncio.to_thread(run_debug_prune, PRUNE_NEWS_DAYS)
                except Exception as e:
                    print(f"⚠️ Debug snapshot cleanup failed (run continues): {e}")

                # Playwright upgrades leave the previous browser builds behind
                # (~650 MB a set); keep only the revisions the installed package uses.
                try:
                    from prune_news import run_playwright_prune
                    await asyncio.to_thread(run_playwright_prune)
                except Exception as e:
                    print(f"⚠️ Playwright cache cleanup failed (run continues): {e}")

            # Disk floor: hear about it before conversions start failing with ENOSPC
            try:
                from prune_news import check_disk_free
                free_gb = await asyncio.to_thread(check_disk_free, self.output_dir)
                if free_gb < DISK_FREE_MIN_GB:
                    print(f"⚠️ Low disk: {free_gb:.1f} GB free (floor {DISK_FREE_MIN_GB} GB)")
                    record_failure(self.failures, "disk", f"{free_gb:.1f} GB free",
                                   f"below the {DISK_FREE_MIN_GB} GB floor")
            except Exception as e:
                print(f"⚠️ Disk check failed (run continues): {e}")

            alert_on_failures(self.failures,
                              run_label=f"{self.processing_mode} pipeline")
            return not self.failures

        except Exception as e:
            print(f"❌ Error during processing: {e}")
            print(f"🔧 Debug info: {traceback.format_exc()}")
            record_failure(self.failures, "conversion", "run aborted", str(e))
            alert_on_failures(self.failures,
                              run_label=f"{self.processing_mode} pipeline")
            return False

        finally:
            # Always close browser session
            await self.browser_manager.close_browser_session()

    async def get_email_content(self, max_emails):
        """Get email content to process"""
        print(f"\n🔍 Searching for up to {max_emails} emails from The Dispatch...")
        messages = self.email_handler.search_dispatch_emails(max_emails)

        if messages is None:
            return None  # search failed — caller alerts
        if not messages:
            return []    # genuinely nothing new (quiet day)

        self.stats['total_emails'] = len(messages)

        # Process email list to extract data
        print(f"\n📧 Processing {len(messages)} emails...")
        return self.email_handler.process_email_list(messages)

    async def get_website_content(self, max_articles):
        """Get website content to process"""
        print(f"\n🔍 Scanning website for up to {max_articles} articles...")

        # Articles the email pipeline already converted (by resolved landing URL),
        # so the scan doesn't produce a second copy under the web headline. Read
        # here, not at construction: main() runs the email pass AFTER building this
        # converter, and its entries must be visible to this run's scan.
        email_tracking = TrackingManager(tracking_file=DISPATCH_EMAIL_TRACKING_FILE)
        self.website_scanner.add_processed_urls(email_tracking.get_processed_urls())

        articles = await self.website_scanner.scan_for_articles(max_articles)
        self.stats['total_articles'] = len(articles)

        if articles:
            self.website_scanner.print_articles_summary()

        # Convert articles to format compatible with email processing
        content_list = []
        for article in articles:
            content_data = self.website_scanner.create_article_data_for_processing(article)
            content_list.append(content_data)

        return content_list

    async def process_items_parallel(self, content_list):
        """Process multiple items in parallel with concurrency limit"""
        # Create a semaphore to limit concurrency
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_CONVERSIONS)

        async def process_with_semaphore(content_data, index):
            async with semaphore:
                return await self.process_single_item_parallel(content_data, index)

        # Create tasks for all items
        tasks = [process_with_semaphore(content_data, i+1) for i, content_data in enumerate(content_list)]

        # Execute in parallel and gather results
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Log any exceptions
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                print(f"❌ Error processing item {i+1}: {result}")
                record_failure(self.failures, "conversion", f"item #{i+1}", str(result))

    async def process_single_item_parallel(self, content_data, index, force_reprocess: bool = False, effective_mode: str = None):
        """Process a single item using a dedicated browser page (for parallel operations)"""
        page = None
        try:
            mode = effective_mode or self.processing_mode
            item_type = "email" if mode == 'email' else "article"
            print(f"\n📄 [{index}] Processing {item_type}: {content_data['subject']}")

            # Check if already processed (skip check when force_reprocess=True)
            if not force_reprocess and self.tracking_manager.is_email_processed(content_data):
                processed_info = self.tracking_manager.get_processed_info(content_data)
                print(f"⏭️  [{index}] SKIPPED - Already processed on {processed_info.get('processed_date', 'unknown date')}")
                self.stats['skipped_duplicates'] += 1
                return True

            # Check for content URL
            content_url = content_data.get('read_online_url')
            if not content_url:
                print(f"❌ [{index}] No URL found for {item_type}, skipping...")
                self.stats['failed_conversions'] += 1
                record_failure(self.failures, "conversion",
                               content_data.get('subject', f'{item_type} #{index}'),
                               "no read-online URL found")
                return False

            print(f"🔗 [{index}] Found URL: {content_url}")

            # Create PDF filename
            pdf_filename = create_safe_pdf_filename(
                content_data['subject'],
                index=index,
                output_dir=self.output_dir,
                prefix=f"dispatch_{mode}"
            )

            # Create a new page for this conversion
            page = await self.browser_manager.create_new_page()

            # Convert URL to PDF
            if FOLLOW_ARTICLE_LINKS and mode == 'website':
                # Create a fresh LinkProcessor per article to avoid shared state in parallel runs
                link_processor = LinkProcessor(self.browser_manager)
                success = await link_processor.process_article_with_links(
                    content_url,
                    str(pdf_filename),
                    page=page
                )
                link_summary = link_processor.get_processing_summary()
                self.stats['total_linked_pages'] += link_summary.get('linked_pages', 0)
                if link_summary.get('linked_pages', 0) > 0:
                    print(f"📄 [{index}] Created multi-page PDF with {link_summary['total_pages']} pages")
            else:
                # Use parallel-safe PDF conversion
                if page:
                    success = await self.browser_manager.convert_url_to_pdf_with_page(
                        content_url,
                        str(pdf_filename),
                        page
                    )
                else:
                    success = await self.browser_manager.convert_url_to_pdf(
                        content_url,
                        str(pdf_filename)
                    )

            if not success:
                print(f"❌ [{index}] Failed to convert to PDF")
                self.stats['failed_conversions'] += 1
                record_failure(self.failures, "conversion",
                               content_data.get('subject', f'item #{index}'),
                               "PDF conversion failed")
                return False

            # Update file size stats
            file_info = get_file_info(pdf_filename)
            if file_info and 'size' in file_info:
                self.stats['total_file_size'] += file_info['size']
                print(f"📄 [{index}] PDF size: {file_info['size_formatted']}")

            # Validate + record in tracking BEFORE uploading. mark_email_processed
            # rejects missing/undersized PDFs (paywall stubs); a rejected PDF must
            # never reach the device, where inventory dedup would then block the
            # real article for good.
            if not self.tracking_manager.mark_email_processed(
                content_data,
                str(pdf_filename),
                remarkable_uploaded=False,
                success=True
            ):
                print(f"❌ [{index}] PDF failed validation, not uploading")
                self.stats['failed_conversions'] += 1
                record_failure(self.failures, "conversion",
                               content_data.get('subject', f'item #{index}'),
                               "PDF failed validation (missing or too small)")
                return False

            # Upload to ReMarkable if enabled
            remarkable_uploaded = False
            if self.stats['remarkable_enabled'] and not self.remarkable_manager.is_available():
                record_failure(self.failures, "upload", pdf_filename.name, "rmapi unavailable")
            elif self.stats['remarkable_enabled']:
                # rmapi is a blocking subprocess (minutes for big PDFs): keep it off the
                # event loop so the other concurrent conversions keep moving.
                upload_success = await asyncio.to_thread(
                    self.remarkable_manager.upload_if_new, pdf_filename, content_data['subject'])
                if upload_success:
                    self.stats['remarkable_uploads'] += 1
                    remarkable_uploaded = True
                else:
                    self.stats['remarkable_failures'] += 1
                    print(f"⚠️ [{index}] Failed to upload to ReMarkable")
                    record_failure(self.failures, "upload", pdf_filename.name,
                                   "upload_if_new failed after retries (see log)")

            if remarkable_uploaded:
                self.tracking_manager.update_remarkable_status(content_data, True)  # saves
            else:
                self.tracking_manager.save_tracking_data()

            print(f"✅ [{index}] Successfully processed: {pdf_filename.name}")
            self.stats['successful_conversions'] += 1

            return True

        except Exception as e:
            item_type = "email" if (effective_mode or self.processing_mode) == 'email' else "article"
            print(f"❌ [{index}] Error processing {item_type}: {e}")
            self.stats['failed_conversions'] += 1
            record_failure(self.failures, "conversion",
                           content_data.get('subject', f'{item_type} #{index}'),
                           f"exception: {e}")
            return False
        finally:
            # Clean up the page
            if page:
                await self.browser_manager.close_page(page)

    # Keep the old method name for backwards compatibility
    async def process_emails(self, max_emails=None, force_reprocess=None, upload_to_remarkable=None):
        """Legacy method for email processing (backwards compatibility)"""
        if self.processing_mode != 'email':
            print("⚠️ process_emails() called but processing mode is not 'email'")
            print(f"Current mode: {self.processing_mode}")

        return await self.process_content(max_emails, force_reprocess, upload_to_remarkable)

    def print_final_summary(self):
        """Print final processing summary"""
        mode_name = "Email" if self.processing_mode == 'email' else "Website"
        print(f"\n🎉 {mode_name} processing complete!")

        # Generate and print summary report
        report = create_summary_report(self.stats)
        print(report)

        # Show tracking summary
        self.tracking_manager.print_tracking_summary()

        # ReMarkable status
        if self.stats['remarkable_enabled']:
            self.remarkable_manager.print_status()

        # Recommendations
        print("\n💡 Next steps:")
        if self.stats['successful_conversions'] > 0:
            print(f"📁 Check '{self.output_dir}' for your PDF files")

        if self.stats['remarkable_uploads'] > 0:
            print("📱 Check your ReMarkable's 'News' folder for uploaded files")

        if self.stats['failed_conversions'] > 0:
            print("🔧 Check debug_html/ folder for snapshots of failed conversions")

    async def process_single_url(self, url):
        """Process a single URL directly, bypassing scanning. Always force-reprocesses."""
        from urllib.parse import urlparse
        # Derive a human-readable title from the URL slug
        path = urlparse(url).path
        segments = [s for s in path.split('/') if s]
        slug = segments[-1] if segments else 'article'
        subject = slug.replace('-', ' ').title()

        content_data = {
            'subject': subject,
            'read_online_url': url,
            'message_id': f"website_{hashlib.md5(url.encode()).hexdigest()}",
            'sender': 'CLI',
            'date': datetime.now().isoformat(),
            'body': '',
            'raw_body': f"<a href='{url}'>{subject}</a>",
            'is_html': True,
            'source': 'cli',
        }

        # This path bypasses process_content(), so honor the upload config here
        # or the per-item upload block is silently skipped.
        self.stats['remarkable_enabled'] = DEFAULT_UPLOAD_TO_REMARKABLE

        print(f"\n🔗 Processing URL: {url}")
        print(f"📄 Derived title: {subject}")
        return await self.process_single_item_parallel(
            content_data, 1,
            force_reprocess=True,
            effective_mode='website'
        )

    def retry_failed_uploads(self, max_items=None, max_age_days=None):
        """Upload PDFs that were converted but never made it to reMarkable.

        `max_items` bounds the work per call (the automatic per-run retry);
        entries older than `max_age_days` are skipped — abandon_stale_pending()
        retires those. Returns (retried, succeeded)."""
        from modules.tracking import entry_is_stale
        if not self.remarkable_manager.is_available():
            print("❌ ReMarkable not available — cannot retry uploads")
            return (0, 0)

        retried = 0
        succeeded = 0
        project_root = Path(__file__).parent

        def eligible(entry):
            if entry.get('remarkable_uploaded') or entry.get('remarkable_expired'):
                return None
            if max_age_days is not None and entry_is_stale(entry, max_age_days):
                return None
            if not entry.get('pdf_path'):
                return None
            pdf_path = Path(entry['pdf_path'])
            if not pdf_path.is_absolute():
                pdf_path = project_root / pdf_path
            return pdf_path if pdf_path.is_file() else None

        def budget_left():
            return max_items is None or retried < max_items

        # --- Modular tracking file (dispatch_tracking.json) ---
        for fingerprint, entry in list(self.tracking_manager.processed_emails.items()):
            if not budget_left():
                break
            pdf_path = eligible(entry)
            if pdf_path is None:
                continue
            print(f"\n📤 Retrying upload: {entry.get('subject', '')[:60]}")
            retried += 1
            title = entry.get('subject', '') or pdf_path.stem
            if self.remarkable_manager.upload_if_new(pdf_path, title):
                self.tracking_manager.processed_emails[fingerprint]['remarkable_uploaded'] = True
                succeeded += 1
        if retried:
            self.tracking_manager.save_tracking_data()

        # --- Email converter tracking file ---
        email_tracking_path = Path(DISPATCH_EMAIL_TRACKING_FILE)
        if email_tracking_path.exists():
            with open(email_tracking_path, 'r') as f:
                email_tracking = json.load(f)

            email_retried = 0
            for fingerprint, entry in email_tracking.items():
                if not budget_left():
                    break
                pdf_path = eligible(entry)
                if pdf_path is None:
                    continue
                print(f"\n📤 Retrying email upload: {entry.get('subject', '')[:60]}")
                email_retried += 1
                retried += 1
                title = entry.get('subject', '') or pdf_path.stem
                if self.remarkable_manager.upload_if_new(pdf_path, title):
                    entry['remarkable_uploaded'] = True
                    succeeded += 1

            if email_retried:
                with open(email_tracking_path, 'w') as f:
                    json.dump(email_tracking, f, indent=2)

        if retried:
            print(f"\n✅ Retry complete: {succeeded}/{retried} uploaded successfully")
        return (retried, succeeded)

    async def cleanup(self):
        """Cleanup resources"""
        await self.browser_manager.close_browser_session()


async def main():
    """Main function"""
    parser = argparse.ArgumentParser(description='The Dispatch PDF Converter')
    parser.add_argument('--url', type=str, default=None,
                        help='Convert a specific URL to PDF directly (skips scanning)')
    parser.add_argument('--skip-email', action='store_true',
                        help='Skip the email converter step')
    parser.add_argument('--retry-uploads', action='store_true',
                        help='Re-upload PDFs that were converted but never uploaded to reMarkable')
    args = parser.parse_args()

    # Exit status: 0 only when every stage completed cleanly. run_pipeline.sh
    # relies on a nonzero exit to send its crash alert.
    ok = True
    converter = None
    try:
        # Create converter instance
        converter = DispatchConverter()

        # --retry-uploads mode: upload PDFs that failed to reach reMarkable
        if args.retry_uploads:
            if not converter.remarkable_manager.is_available():
                print("❌ reMarkable is unavailable")
                return 1
            retried, succeeded = converter.retry_failed_uploads()
            return 0 if succeeded == retried else 1

        # Print startup banner
        converter.print_startup_banner()

        # --url mode: process a single URL directly
        if args.url:
            if not await converter.initialize():
                alert_on_failures(converter.failures, run_label="url pipeline")
                return EXIT_FAILURE_ALERTED
            try:
                ok = await converter.process_single_url(args.url)
                converter.print_final_summary()
            finally:
                await converter.cleanup()
            alert_on_failures(converter.failures, run_label="url pipeline")
            ok = ok and not converter.failures
            # Preserve prior behavior: the email converter still runs after a --url job.
            if not args.skip_email:
                ok = await _run_email_pipeline() and ok
        # Normal mode: scan and process (email or website based on PROCESSING_MODE in .env)
        else:
            # Run the EMAIL pipeline FIRST. It renders newsletters cleanly from the
            # "Read Online" URL, so its PDF lands on the device before the website
            # pipeline's heavier render of the same article — which the inventory
            # dedup then skips. If the email pipeline fails, the website pipeline
            # still runs below as a fallback.
            if not args.skip_email:
                ok = await _run_email_pipeline()

            # Defer to config (.env): process_content falls back to
            # DEFAULT_FORCE_REPROCESS / DEFAULT_UPLOAD_TO_REMARKABLE when args are None.
            ok = await converter.process_content() and ok

    except KeyboardInterrupt:
        print("\n👋 Process interrupted by user")
        return 130
    except Exception as e:
        print(f"❌ CRITICAL ERROR: {e}")
        print(f"🔧 DEBUG: {traceback.format_exc()}")
        failures = converter.failures if converter is not None else []
        record_failure(failures, "conversion", "run crashed", str(e))
        alert_on_failures(failures, run_label="main")
        return EXIT_FAILURE_ALERTED

    return 0 if ok else EXIT_FAILURE_ALERTED


def hard_exit(code):
    """Exit immediately with `code` once main() has returned.

    sys.exit() would still run interpreter teardown: joining threads, closing
    the event loop's remaining transports, waiting on subprocess pipes. With a
    Chromium that stopped answering, any of those can block, and a cron job
    that never exits is worse than one that skips teardown (see the 27-day
    hang of 2026-08-19). Everything that matters — tracking JSONs, alerts,
    the failure report — has already been written by the time main() returns.
    stdout/stderr are flushed first because cron redirects them to a
    block-buffered log file.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


if __name__ == "__main__":
    # Print welcome message
    print("🚀 THE DISPATCH PDF CONVERTER - MODULAR VERSION")
    print("=" * 65)
    print("⚙️  Configuration:")
    print("   📁 .env file: Customize settings in .env file")
    print("   🔄 PROCESSING_MODE: Set to 'email' or 'website' in .env")
    print("   📧 Email mode: Process emails from Gmail")
    print("   🌐 Website mode: Scan thedispatch.com for articles")
    print("\n🔧 Environment setup:")
    print("   1. Copy .env.example to .env and customize")
    print("   2. Set PROCESSING_MODE=email or PROCESSING_MODE=website")
    print("   3. For email mode: Download Google OAuth credentials")
    print("   4. Install dependencies: pip install -r requirements.txt")
    print("   5. Install Playwright browsers: playwright install")
    print("   6. Setup rmapi for ReMarkable (optional)")
    print("\n💡 Configuration options in .env:")
    print("   PROCESSING_MODE=website          # Switch to website scanning")
    print("   MAX_EMAILS=10                    # Number of emails (email mode)")
    print("   MAX_ARTICLES=15                  # Number of articles (website mode)")
    print("   FORCE_REPROCESS=true             # Reprocess already converted content")
    print("   UPLOAD_TO_REMARKABLE=false       # Disable ReMarkable upload")
    print("   WEBSITE_SECTIONS=newsletters,morning-dispatch  # Sections to scan")
    print("   SKIP_KEYWORDS=podcast,video      # Keywords to skip in titles")
    print("   FOLLOW_ARTICLE_LINKS=true        # Include linked pages in PDFs")
    print("\nPress ENTER to start...")
    # input()

    try:
        hard_exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n👋 Goodbye!")
        sys.exit(130)
    except Exception as e:
        print(f"❌ CRITICAL ERROR: {e}")
        sys.exit(1)
