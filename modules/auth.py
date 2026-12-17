#!/usr/bin/env python3
"""
Authentication manager for Google OAuth and The Dispatch
"""

import os
import pickle
import json
import sys
import time
import asyncio
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from config.settings import (
    GOOGLE_SCOPES, CREDENTIALS_FILE, TOKEN_FILE, COOKIES_FILE,
    DISPATCH_BASE_URL, BROWSER_HEADLESS,
)

# Reads the page's own login state. The Dispatch gates its account UI with
# Alpine `x-show="$store.user.loaded && $store.user.valid"`; the markup itself
# (Log Out / My Account) is in the DOM for every visitor, so only the store
# tells the truth. Polls briefly because the store is populated asynchronously
# (Piano) after load. Returns {loaded, valid}; never throws into Python.
LOGIN_STATE_JS = """
async () => {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    try {
      const s = window.Alpine && Alpine.store && Alpine.store('user');
      if (s && s.loaded) return {loaded: true, valid: !!s.valid};
    } catch (e) {}
    await new Promise(r => setTimeout(r, 250));
  }
  return {loaded: false, valid: false};
}
"""


async def is_logged_in(page):
    """True only when the page reports a loaded AND valid member session.

    Anything else — store never loaded, Alpine missing, evaluate failed — is
    False, so an undetectable state fails closed and gets alerted rather than
    proceeding as if signed in (the failure mode this replaced).
    """
    try:
        state = await page.evaluate(LOGIN_STATE_JS)
    except Exception as e:
        print(f"⚠️ Could not read login state: {e}")
        return False
    if not isinstance(state, dict):
        return False
    return bool(state.get('loaded')) and bool(state.get('valid'))


class AuthManager:
    """Handles Google OAuth and The Dispatch authentication"""

    def __init__(self):
        self.creds = None
        self.service = None
        self.user_info = None
        self.authenticated_with_dispatch = False
        # Why the last Dispatch auth test failed, for the alert: "site unreachable"
        # (timeouts, DNS, 5xx) vs "cookies expired" (site answered: not a member).
        self.dispatch_auth_failure = None

    def authenticate_google(self, *, interactive=None):
        """Authenticate with Google (for both Gmail and The Dispatch)"""
        if interactive is None:
            interactive = sys.stdin.isatty()
        print("🔐 Authenticating with Google...")
        creds = None

        if TOKEN_FILE.exists():
            with open(TOKEN_FILE, 'rb') as token:
                creds = pickle.load(token)

        # A token from before a scope addition (e.g. gmail.send for failure
        # alerts) stays "valid" but can't use the new scope — force re-consent.
        if creds and not set(GOOGLE_SCOPES).issubset(set(creds.scopes or [])):
            print("🔐 Stored Google token is missing newly required scopes — re-consent needed")
            creds = None

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except Exception as e:
                    print(f"🔧 Token refresh failed: {e}")
                    creds = None

            if not creds:
                if not interactive:
                    print("❌ Google token needs interactive reauthorization")
                    return False
                if not CREDENTIALS_FILE.exists():
                    print(f"❌ Please download Google OAuth credentials as '{CREDENTIALS_FILE}'")
                    return False

                flow = InstalledAppFlow.from_client_secrets_file(
                    CREDENTIALS_FILE, GOOGLE_SCOPES)
                creds = flow.run_local_server(port=8080)

            with open(TOKEN_FILE, 'wb') as token:
                pickle.dump(creds, token)

        self.creds = creds
        self.service = build('gmail', 'v1', credentials=creds)

        # Get user info for The Dispatch login
        try:
            oauth_service = build('oauth2', 'v2', credentials=creds)
            self.user_info = oauth_service.userinfo().get().execute()
            print(f"✅ Authenticated as: {self.user_info.get('email')}")
        except Exception as e:
            print(f"⚠️ Could not get user info: {e}")
            self.user_info = {'email': 'unknown@gmail.com'}

        print("✅ Google authentication complete")
        return True

    # ---- cookie jars (one per site; loaded into the shared browser context) ----

    async def _save_cookies(self, browser_context, domain, path, label):
        """Persist the context's cookies for `domain` to `path`."""
        try:
            if not browser_context:
                print(f"⚠️ No browser context available for saving {label} cookies")
                return False
            cookies = [c for c in await browser_context.cookies()
                       if domain in c.get('domain', '')]
            if not cookies:
                print(f"⚠️ No {label} cookies found to save")
                return False
            with open(path, 'w') as f:
                json.dump(cookies, f, indent=2)
            print(f"✅ Saved {len(cookies)} {label} cookies to {path}")
            return True
        except Exception as e:
            print(f"❌ Error saving {label} cookies: {e}")
            return False

    async def _load_cookies(self, browser_context, path, label):
        """Add the saved cookies at `path` to the context, dropping any already
        expired (e.g. Cloudflare's ~30-minute __cf_bm) so add_cookies never chokes."""
        try:
            if not Path(path).exists():
                print(f"📝 No saved {label} cookies found at {path}")
                return False
            if not browser_context:
                print(f"⚠️ No browser context available for loading {label} cookies")
                return False
            with open(path, 'r') as f:
                cookies = json.load(f)
            now = time.time()
            live = [c for c in cookies
                    if not c.get('expires') or c['expires'] < 0 or c['expires'] > now]
            if not live:
                print(f"⚠️ All saved {label} cookies have expired")
                return False
            await browser_context.add_cookies(live)
            print(f"✅ Loaded {len(live)} {label} cookies from {path}")
            return True
        except Exception as e:
            print(f"❌ Error loading {label} cookies: {e}")
            return False

    async def save_dispatch_cookies(self, browser_context):
        """Save The Dispatch browser cookies to file"""
        return await self._save_cookies(browser_context, 'thedispatch.com', COOKIES_FILE, 'Dispatch')

    async def load_dispatch_cookies(self, browser_context):
        """Load The Dispatch browser cookies from file"""
        return await self._load_cookies(browser_context, COOKIES_FILE, 'Dispatch')

    # ---- The Dispatch ----

    DISPATCH_AUTH_ATTEMPTS = 2

    async def test_dispatch_authentication(self, page):
        """Test if we're already authenticated with The Dispatch.

        Two attempts: a single slow homepage load (2026-10-31, 30 s timeout)
        used to fire a "cookies expired?" alert that the very next run
        disproved. Sets `dispatch_auth_failure` so the alert can say whether
        the site never answered or answered "not a member".
        """
        print("🔍 Testing existing authentication...")
        self.dispatch_auth_failure = None
        last_error = None
        for attempt in range(1, self.DISPATCH_AUTH_ATTEMPTS + 1):
            try:
                await page.goto(DISPATCH_BASE_URL, timeout=30000)
                await asyncio.sleep(3)
            except Exception as e:
                last_error = e
                print(f"⚠️ Error testing authentication (attempt {attempt}): {e}")
                continue
            last_error = None
            if await is_logged_in(page):
                print("✅ Already authenticated with saved cookies!")
                self.authenticated_with_dispatch = True
                return True
            print(f"❌ Not authenticated (attempt {attempt}) - the site reports no valid member session")

        if last_error is not None:
            self.dispatch_auth_failure = (
                f"site unreachable after {self.DISPATCH_AUTH_ATTEMPTS} attempts: {last_error}")
        else:
            self.dispatch_auth_failure = (
                f"site answered {self.DISPATCH_AUTH_ATTEMPTS}x with no member session (cookies expired)")
        return False

    async def _check_logged_in_quietly(self, page):
        """Quietly check if logged in without navigation or verbose output"""
        return await is_logged_in(page)

    async def authenticate_with_dispatch(self, page, browser_context, interactive=None):
        """Authenticate with The Dispatch using saved cookies or manual login.

        Returns False (never a hopeful True) when we cannot confirm a login, so the
        caller can alert. `interactive=None` auto-detects: a manual login is only
        possible with a terminal to read and a visible browser window to type into.
        """
        if self.authenticated_with_dispatch:
            return True
        if interactive is None:
            interactive = sys.stdin.isatty() and not BROWSER_HEADLESS

        try:
            print("🔐 Authenticating with The Dispatch...")

            # First, try to load existing cookies
            cookies_loaded = await self.load_dispatch_cookies(browser_context)

            if cookies_loaded:
                # Test if the loaded cookies work
                if await self.test_dispatch_authentication(page):
                    return True
                else:
                    print("🔄 Saved cookies expired or invalid, need fresh authentication")

            if not interactive:
                # Cron / headless: nobody can complete a magic-link login here. Fail
                # closed and keep the existing cookie file for the interactive refresh.
                print("❌ Not logged in to The Dispatch and no interactive session to log in with")
                print("💡 Refresh cookies: run ./refresh_tokens_mac.sh (or main.py in a terminal)")
                return False

            # If we get here, we need to authenticate manually
            print("🔑 Manual authentication required")
            print("=" * 50)
            print("INSTRUCTIONS:")
            print("1. A browser window is now open")
            print("2. Navigate to The Dispatch and log in using your magic link")
            print("3. Complete the authentication process")
            print("4. Login will be detected automatically")
            print("5. Your session will be saved for future runs")
            print("=" * 50)

            # Open The Dispatch homepage
            await page.goto(DISPATCH_BASE_URL, timeout=30000)
            await asyncio.sleep(2)

            # Poll for login completion instead of waiting for ENTER
            print("\n⏳ Waiting for login (checking every 3 seconds)...")
            max_wait_seconds = 300  # 5 minutes timeout
            check_interval = 3
            elapsed = 0

            while elapsed < max_wait_seconds:
                await asyncio.sleep(check_interval)
                elapsed += check_interval

                # Check if logged in
                if await self._check_logged_in_quietly(page):
                    print("\n✅ Login detected!")
                    await self.save_dispatch_cookies(browser_context)
                    print("✅ Authentication successful and cookies saved!")
                    self.authenticated_with_dispatch = True
                    return True

                # Show progress every 15 seconds
                if elapsed % 15 == 0:
                    print(f"⏳ Still waiting for login... ({elapsed}s elapsed)")

            # Timeout reached
            print(f"\n⏰ Timeout after {max_wait_seconds}s - checking final state...")
            if await self.test_dispatch_authentication(page):
                await self.save_dispatch_cookies(browser_context)
                print("✅ Authentication successful and cookies saved!")
                self.authenticated_with_dispatch = True
                return True
            else:
                print("❌ Authentication verification failed — existing cookie file left untouched")
                return False

        except Exception as e:
            print(f"❌ Authentication error: {e}")
            return False

    def get_gmail_service(self):
        """Get authenticated Gmail service"""
        if not self.service:
            self.authenticate_google()
        return self.service

    def get_user_email(self):
        """Get authenticated user's email"""
        if not self.user_info:
            return "unknown@gmail.com"
        return self.user_info.get('email', 'unknown@gmail.com')

    def is_authenticated(self):
        """Check if authenticated with both Google and The Dispatch"""
        return bool(self.creds and self.authenticated_with_dispatch)