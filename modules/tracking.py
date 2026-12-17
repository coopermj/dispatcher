#!/usr/bin/env python3
"""
Tracking manager for duplicate detection and processing history
"""

import json
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path

from config.settings import TRACKING_FILE, MIN_PDF_SIZE_BYTES, PRUNE_NEWS_DAYS
from urllib.parse import urlsplit


def normalize_article_url(url):
    """Canonical form for comparing article addresses across the two pipelines:
    lowercase scheme/host, no query string or fragment, no trailing slash.
    The newsletter's "Read Online" link lands on the article with utm_* params
    attached; the website scanner sees the bare path. Both must compare equal."""
    if not url:
        return ""
    parts = urlsplit(str(url).strip())
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"


def _entry_timestamp(entry):
    """When this item was produced: processed_date, else the PDF's mtime, else None."""
    pd = entry.get('processed_date')
    if pd:
        try:
            return datetime.fromisoformat(pd).timestamp()
        except ValueError:
            pass
    pp = entry.get('pdf_path')
    if pp and os.path.exists(pp):
        return os.path.getmtime(pp)
    return None


def entry_is_stale(entry, days, now=None):
    """True if the item is older than `days`. Stale pending uploads are not worth
    delivering (the device prune would remove them within a run) and must not keep
    'done' hostage to a local file forever."""
    ts = _entry_timestamp(entry)
    if ts is None:
        return False
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    return ts <= now_ts - days * 86400


class TrackingManager:
    """Manages email processing tracking and duplicate detection"""

    def __init__(self, tracking_file=None, *, read_only=False):
        self.read_only = read_only
        # Default to the shared website tracking file; the email pipeline passes
        # its own path so the two pipelines keep separate tracking state.
        self.tracking_file = tracking_file if tracking_file is not None else TRACKING_FILE
        self.processed_emails = {}
        self.load_tracking_data()

    def load_tracking_data(self):
        """Load previously processed email tracking data"""
        try:
            if Path(self.tracking_file).exists():
                with open(self.tracking_file, 'r') as f:
                    self.processed_emails = json.load(f)
                self._backfill_success()
                print(f"📊 Loaded tracking data: {len(self.processed_emails)} previously processed emails")
            else:
                self.processed_emails = {}
                print("📊 No previous tracking data found - starting fresh")
        except Exception as e:
            print(f"⚠️ Error loading tracking data: {e}")
            self.processed_emails = {}

    def _backfill_success(self):
        """Backfill `success: True` for legacy entries missing the field.

        Older email-pipeline entries were written without a `success` flag, which
        is_email_processed() requires. Every persisted entry represents a completed
        conversion, so a missing flag means success. Idempotent; only fills, never
        overwrites an explicit value.
        """
        for entry in self.processed_emails.values():
            if isinstance(entry, dict) and 'success' not in entry:
                entry['success'] = True

    def save_tracking_data(self):
        """Save processed email tracking data"""
        if self.read_only:
            raise RuntimeError("Cannot write through a read-only tracking manager")
        try:
            with open(self.tracking_file, 'w') as f:
                json.dump(self.processed_emails, f, indent=2)
            print(f"💾 Saved tracking data: {len(self.processed_emails)} processed emails")
        except Exception as e:
            print(f"⚠️ Error saving tracking data: {e}")

    def get_email_fingerprint(self, email_data):
        """Create a unique fingerprint for an email based on multiple attributes"""
        # Use multiple attributes to create a robust fingerprint
        fingerprint_data = {
            'subject': email_data.get('subject', ''),
            'sender': email_data.get('sender', ''),
            'date': email_data.get('date', ''),
            'message_id': email_data.get('message_id', '')
        }

        # Create hash from the combined data
        fingerprint_string = json.dumps(fingerprint_data, sort_keys=True)
        return hashlib.md5(fingerprint_string.encode()).hexdigest()

    def is_url_processed(self, url):
        """Check if a URL has been successfully processed before (for early duplicate detection)"""
        # Check all tracked items for matching URL
        wanted = normalize_article_url(url)
        for fingerprint, data in self.processed_emails.items():
            stored_url = normalize_article_url(data.get('read_online_url', ''))
            message_id = data.get('message_id', '')
            url_hash = f"website_{hashlib.md5(url.encode()).hexdigest()}"

            # Permanently expired entries always count as processed — never re-send
            if data.get('remarkable_expired'):
                if (stored_url and stored_url == wanted) or message_id == url_hash:
                    return True
                continue

            if not data.get('success', False):
                continue

            url_matches = (stored_url and stored_url == wanted) or (message_id == url_hash)
            if not url_matches:
                continue

            # If already uploaded to reMarkable, local PDF is irrelevant
            if data.get('remarkable_uploaded'):
                return True

            # Not yet uploaded — only count it if the local PDF still exists
            pdf_path = data.get('pdf_path', '')
            if pdf_path and os.path.exists(pdf_path):
                return True

        return False

    def get_processed_urls(self):
        """Normalized set of every successfully processed article URL.

        Includes both the URL we were given (`read_online_url`) and, for emails,
        where the browser actually landed (`resolved_url`) — the latter is what
        the website scanner can match against."""
        processed_urls = set()

        def _urls(data):
            return {normalize_article_url(data.get(k, ''))
                    for k in ('read_online_url', 'resolved_url')} - {""}

        for fingerprint, data in self.processed_emails.items():
            # Permanently expired entries are always treated as processed
            if data.get('remarkable_expired'):
                processed_urls |= _urls(data)
                continue

            if not data.get('success', False):
                continue

            urls = _urls(data)
            if not urls:
                continue

            # If already uploaded to reMarkable, local PDF existence is irrelevant
            if data.get('remarkable_uploaded'):
                processed_urls |= urls
                continue

            # Not yet uploaded — only count if the local PDF still exists
            pdf_path = data.get('pdf_path', '')
            if pdf_path and os.path.exists(pdf_path):
                processed_urls |= urls

        return processed_urls

    def get_processed_subjects(self):
        """Get a set of all successfully processed subjects/titles for fast lookup"""
        processed_subjects = set()

        for fingerprint, data in self.processed_emails.items():
            if not data.get('success', False):
                continue

            subject = data.get('subject', '')
            if not subject:
                continue

            # If already uploaded to reMarkable, local PDF existence is irrelevant
            if data.get('remarkable_uploaded'):
                processed_subjects.add(subject.lower().strip())
                continue

            # Not yet uploaded — only count if the local PDF still exists
            pdf_path = data.get('pdf_path', '')
            if pdf_path and os.path.exists(pdf_path):
                processed_subjects.add(subject.lower().strip())

        return processed_subjects

    def is_email_processed(self, email_data):
        """Check if an email has been successfully processed before"""
        fingerprint = self.get_email_fingerprint(email_data)
        processed_info = self.processed_emails.get(fingerprint)

        if not processed_info:
            return False

        if processed_info.get('web_duplicate'):
            # Recheck the original article, in case a pending web PDF disappeared.
            urls = TrackingManager(TRACKING_FILE, read_only=True).get_processed_urls()
            return any(normalize_article_url(processed_info.get(k)) in urls
                       for k in ('resolved_url', 'read_online_url'))

        # Permanently expired — treat as processed, never re-gather or re-send
        if processed_info.get('remarkable_expired'):
            return True

        # Only consider it processed if it was successful
        if not processed_info.get('success', False):
            return False

        # If already uploaded to reMarkable, local PDF existence is irrelevant
        if processed_info.get('remarkable_uploaded'):
            return True

        # Not yet uploaded — verify the PDF still exists so it can be (re)uploaded
        pdf_path = processed_info.get('pdf_path', '')
        if pdf_path and os.path.exists(pdf_path):
            return True

        # PDF is gone and was never uploaded. Recent: re-gather (regenerate +
        # upload is the right recovery). Older than the prune window: not worth
        # it — mark expired so it's never re-gathered and nothing depends on the file.
        if self.read_only:
            return entry_is_stale(processed_info, PRUNE_NEWS_DAYS)
        if entry_is_stale(processed_info, PRUNE_NEWS_DAYS):
            print(f"🧹 PDF missing, never uploaded, older than {PRUNE_NEWS_DAYS}d — marking expired: {pdf_path}")
            processed_info['remarkable_expired'] = True
            processed_info['abandoned'] = 'pdf missing past prune window'
            self.save_tracking_data()
            return True
        print(f"🔄 PDF missing and not uploaded to reMarkable, will re-process: {pdf_path}")
        del self.processed_emails[fingerprint]
        self.save_tracking_data()
        return False

    def mark_web_duplicate(self, email_data):
        """Remember the redirect without claiming another PDF or device upload."""
        fingerprint = self.get_email_fingerprint(email_data)
        self.processed_emails[fingerprint] = {
            'subject': email_data['subject'],
            'processed_date': datetime.now().isoformat(),
            'resolved_url': email_data.get('resolved_url', ''),
            'read_online_url': email_data['read_online_url'],
            'web_duplicate': True,
            'success': True,
        }
        self.save_tracking_data()

    def mark_email_processed(self, email_data, pdf_path, remarkable_uploaded=False, success=True):
        """Mark an email as processed and store metadata (only if successful)"""
        if not success:
            print("⚠️ Not tracking failed conversion")
            return False

        # Verify PDF was actually created and is valid
        if not os.path.exists(pdf_path):
            print(f"⚠️ PDF file not found, not tracking: {pdf_path}")
            return False

        # Check minimum file size
        try:
            file_size = os.path.getsize(pdf_path)
            if file_size < MIN_PDF_SIZE_BYTES:
                print(f"⚠️ PDF file too small ({file_size} bytes), not tracking: {pdf_path}")
                return False
        except OSError:
            print(f"⚠️ Cannot access PDF file, not tracking: {pdf_path}")
            return False

        fingerprint = self.get_email_fingerprint(email_data)

        self.processed_emails[fingerprint] = {
            'subject': email_data.get('subject', ''),
            'sender': email_data.get('sender', ''),
            'date': email_data.get('date', ''),
            'message_id': email_data.get('message_id', ''),
            'read_online_url': email_data.get('read_online_url', ''),  # Store URL for duplicate detection
            'resolved_url': email_data.get('resolved_url', ''),  # where the browser landed (cross-pipeline dedup)
            'processed_date': datetime.now().isoformat(),
            'pdf_path': str(pdf_path),
            'pdf_size': file_size,
            'remarkable_uploaded': remarkable_uploaded,
            'fingerprint': fingerprint,
            'success': True  # Only successful conversions are tracked
        }

        print(f"✅ Email marked as successfully processed in tracking")
        return True

    def get_processed_info(self, email_data):
        """Get processing info for an email if it exists"""
        fingerprint = self.get_email_fingerprint(email_data)
        return self.processed_emails.get(fingerprint)

    def get_processed_count(self):
        """Get count of previously processed emails"""
        return len(self.processed_emails)

    def list_processed_emails(self, limit=10):
        """List recently processed emails"""
        if not self.processed_emails:
            return []

        # Sort by processed_date (most recent first)
        sorted_emails = sorted(
            (entry for entry in self.processed_emails.values() if not entry.get('web_duplicate')),
            key=lambda x: x.get('processed_date', ''),
            reverse=True
        )

        return sorted_emails[:limit]

    def cleanup_tracking_data(self, output_dir=None):
        """Remove tracking entries for PDFs that no longer exist or failed conversions"""
        cleaned_count = 0
        to_remove = []
        marked_expired = 0

        for fingerprint, data in self.processed_emails.items():
            # Never remove entries pruned from reMarkable — they block re-gathering
            if data.get('remarkable_expired'):
                continue

            should_remove = False

            # Remove if not marked as successful
            if not data.get('success', False):
                print(f"🧹 Removing failed conversion: {data.get('subject', 'Unknown')[:50]}...")
                should_remove = True
            elif not data.get('remarkable_uploaded'):
                # Not yet uploaded — remove if PDF is missing (will be re-processed)
                pdf_path = data.get('pdf_path', '')
                if pdf_path and not os.path.exists(pdf_path):
                    if entry_is_stale(data, PRUNE_NEWS_DAYS):
                        # Too old to re-gather: remember it as done instead of dropping it
                        data['remarkable_expired'] = True
                        data['abandoned'] = 'pdf missing past prune window'
                        marked_expired += 1
                    else:
                        print(f"🧹 Removing missing PDF (not uploaded): {pdf_path}")
                        should_remove = True
            # If remarkable_uploaded=True, keep the entry regardless of local PDF

            if should_remove:
                to_remove.append(fingerprint)
                cleaned_count += 1

        for fingerprint in to_remove:
            del self.processed_emails[fingerprint]

        if marked_expired:
            print(f"🧹 Marked {marked_expired} stale never-uploaded entries expired (won't re-gather)")
        if cleaned_count > 0:
            print(f"🧹 Cleaned up {cleaned_count} invalid tracking entries")
        if cleaned_count or marked_expired:
            self.save_tracking_data()

        return cleaned_count

    def get_processing_stats(self):
        """Get statistics about successfully processed emails"""
        if not self.processed_emails:
            return {
                'total': 0,
                'uploaded_to_remarkable': 0,
                'failed_uploads': 0,
                'total_size': 0
            }

        # Only count successful conversions
        successful_emails = [
            email for email in self.processed_emails.values()
            if email.get('success', False) and not email.get('web_duplicate')
        ]

        total = len(successful_emails)
        uploaded = sum(1 for email in successful_emails
                       if email.get('remarkable_uploaded', False))
        failed_uploads = total - uploaded
        total_size = sum(email.get('pdf_size', 0) for email in successful_emails)

        return {
            'total': total,
            'uploaded_to_remarkable': uploaded,
            'failed_uploads': failed_uploads,
            'total_size': total_size
        }

    def print_tracking_summary(self):
        """Print a summary of tracking status"""
        print("\n📊 TRACKING SUMMARY")
        print("=" * 50)

        stats = self.get_processing_stats()
        print(f"📝 Successfully processed emails: {stats['total']}")
        print(f"📤 Uploaded to ReMarkable: {stats['uploaded_to_remarkable']}")
        print(f"❌ Failed uploads: {stats['failed_uploads']}")

        if stats['total_size'] > 0:
            size_mb = stats['total_size'] / (1024 * 1024)
            print(f"📁 Total PDF size: {size_mb:.1f} MB")

        if stats['total'] > 0:
            print("\n📋 Recently processed emails:")
            recent = self.list_processed_emails(5)
            for i, email in enumerate(recent, 1):
                size_info = ""
                if email.get('pdf_size'):
                    size_kb = email['pdf_size'] / 1024
                    size_info = f" ({size_kb:.1f} KB)"

                print(f"  {i}. {email.get('subject', 'No Subject')[:50]}...{size_info}")
                print(f"     📅 {email.get('processed_date', 'Unknown date')}")
                print(f"     📤 ReMarkable: {'✅' if email.get('remarkable_uploaded') else '❌'}")
        else:
            print("\n📋 No successfully processed emails yet")
        print("=" * 50)

    def export_tracking_data(self, export_path):
        """Export tracking data to a file"""
        try:
            with open(export_path, 'w') as f:
                json.dump(self.processed_emails, f, indent=2)
            print(f"📤 Exported tracking data to: {export_path}")
            return True
        except Exception as e:
            print(f"❌ Error exporting tracking data: {e}")
            return False

    def import_tracking_data(self, import_path):
        """Import tracking data from a file"""
        try:
            with open(import_path, 'r') as f:
                imported_data = json.load(f)

            # Merge with existing data
            original_count = len(self.processed_emails)
            self.processed_emails.update(imported_data)
            new_count = len(self.processed_emails)

            print(f"📥 Imported tracking data from: {import_path}")
            print(f"📊 Added {new_count - original_count} new entries")

            self.save_tracking_data()
            return True
        except Exception as e:
            print(f"❌ Error importing tracking data: {e}")
            return False

    def reset_tracking_data(self):
        """Reset all tracking data (use with caution)"""
        self.processed_emails = {}
        self.save_tracking_data()
        print("🗑️ All tracking data has been reset")

    def update_remarkable_status(self, email_data, uploaded=True):
        """Update the ReMarkable upload status for a processed email"""
        fingerprint = self.get_email_fingerprint(email_data)
        if fingerprint in self.processed_emails:
            self.processed_emails[fingerprint]['remarkable_uploaded'] = uploaded
            self.save_tracking_data()
            print(f"📤 Updated ReMarkable status for: {email_data.get('subject', 'Unknown')[:50]}...")
            return True
        return False